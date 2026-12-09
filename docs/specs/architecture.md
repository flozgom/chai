# Spec: architecture

> **Living spec**: describes how the SDK behaves *now*. Each change edits it in place, and the spec gate reviews that diff. History lives in `docs/intents/`, `docs/plans/` and git.
> Last changed by: [`004-logging`](../plans/004-logging.md) (Logging). Before that, [`002-workflow-controls`](../plans/002-workflow-controls.md) (Enforcement), and before that, [`001-sdk-v1`](../plans/001-sdk-v1.md): its v1 content was reconstructed after the fact from `docs/PLAN.md` (baseline commit `382eeea`). Statements were consolidated and corrected to match the code as built; the original wording is recoverable with `git show 382eeea:docs/PLAN.md`.
> Covers: ground rules, architecture, logging, cross-cutting flagged concerns.

## Ground rules

- **Python 3.10+.** No `StrEnum`, `Self`, `tomllib`, or `except*`. Every module uses `from __future__ import annotations`.
- **Driver: `clickhouse-connect`.**
  - It's the official ClickHouse Python client.
  - It talks HTTP on port 8123, so it works behind proxies and with ClickHouse Cloud.
  - It supports server-side parameter binding (`{name:Type}`).
  - We don't need `clickhouse-driver`'s native protocol for this scope.
- **Real ClickHouse in Docker *and* a fake transport.**
  - Everything SDK-specific (inference, validation, coercion, truncation, SQL building) is unit-tested against `FakeTransport`, so `pytest` passes without Docker.
  - An `integration` suite proves the SQL actually runs on a pinned ClickHouse version (25.8).
- **One runtime dependency.** Dev dependencies: pytest, pytest-cov, ruff, mypy.
- **Tooling: uv.**
  - Uses the `uv_build` backend, a PEP 735 `[dependency-groups]` dev group, and a committed `uv.lock`.
  - `.python-version` pins 3.10, the minimum, so local development catches anything that needs 3.11+.
  - `make test-matrix` runs the unit tests on 3.10–3.13.
- **Tests:** `tests/unit` (FakeTransport, no Docker) and `tests/integration` (marked `integration`) are packages, because both contain `test_ingest.py`, `test_query.py` and `test_search.py`.
- **Out of scope for v1:** an async client.
- **Enforcement (since 002):** checks are triggered, not remembered.
  - A Claude Code **Stop hook** runs `make check` before a turn that changed the code can end, compared with a fingerprint taken when the turn started. It blocks up to 3 times per turn, then lets the turn end and tells the user.
  - **`/gate`** runs the verifier and reviewer before the code owner's accept.
  - **CI** (`.github/workflows/ci.yml`) runs the same `make` targets, plus integration tests and both examples against ClickHouse 25.8, on every push and pull request. It's the backstop for whatever the hook can't see: human commits, other tools, and sessions where the hook didn't load.
- **Result types are frozen dataclasses, not pydantic.** The rationale is in README, "Known limitations and deliberate omissions".

## Architecture

```
chai.Client                       <- the only class users need
  ├── ingest()  -> ingest.py      -> schema/inference.py, schema/validation.py
  ├── query()   -> query.py       -> coercion + budget/truncation
  └── search()  -> search.py      -> cosineDistance SQL, dimension checks
        │
        ▼
  Transport (Protocol)            <- seam for tests
    ├── ClickHouseConnectTransport (real)
    └── FakeTransport (tests/conftest.py)
```

- Return values are frozen dataclasses (`IngestReport`, `QueryResult`, `SearchResult`) with no driver types leaking through.
- Errors form a single hierarchy rooted at `ChaiError`. Every driver exception is wrapped and keeps its ClickHouse error code.
- Identifiers are validated and backtick-quoted by `_sql.quote_identifier`. Values are **always** bound as server-side parameters, never interpolated into SQL.
- Table introspection goes through a single helper, `_introspect.describe_table()`, used by both ingest and search.
- **`Transport` Protocol (since 004):** `command` and `insert` take an optional `settings` mapping, as `query` always did; it carries the `query_id`. `Client(transport=...)` accepts any object with these signatures, and a custom transport written against the v1 signatures must add the parameter.

## Logging

A contract, not a convenience. It's stdlib `logging` only, with no dependency. Intent: [004](../intents/004-logging.md).

- **Library etiquette.**
  - The `chai` logger has a `NullHandler` and nothing else. The SDK never adds handlers or sets levels or formatters, so an application that doesn't configure logging sees no output.
  - Loggers per module: `chai.transport`, `chai.query`, `chai.search` and `chai.ingest`.
  - Messages use lazy `%` arguments. Anything costlier than that is guarded by `isEnabledFor`. The existing performance tests must stay green.
- **Levels have fixed meanings:**

  | Level | What | Where |
  |---|---|---|
  | DEBUG | One line before and one after every statement the SDK sends: kind (`query` / `command` / `insert`), `query_id`, SQL text, **parameter names**, settings, then elapsed ms and rows (read or written). Insert lines carry the table, the column names and the chunk's row count. | `chai.transport` |
  | DEBUG | Operation outcome: rows returned, `truncated` and its reason (query); probe dimension and hit count (search); rows dropped for a non-finite distance (search); chunk progress (ingest) | `chai.query`, `chai.search`, `chai.ingest` |
  | INFO | State changes only: `CREATE TABLE` issued (table, column count), `DROP TABLE` issued, and per call "wrote N of M rows (K rejected)" | `chai.ingest` |
  | WARNING | Lossy or surprising decisions, one per WARNING `InferenceDecision` (unchanged from v1) | `chai.ingest` |
  | ERROR | **Never** for exceptions the SDK raises. The `ChaiError` is the report, and logging it as well would report every failure twice. A failed statement gets a DEBUG line with its `query_id` and the ClickHouse error **code and name** only; any other exception is named by its class only. A partly failed ingest still gets its INFO "wrote N of M rows (K rejected), then chunk i/n failed"; a `QueryError` without a ClickHouse code (raised by the driver) is named by class. | n/a |
- **Never logged, at any level:**
  - parameter values;
  - row or cell data, including inserted rows and query results;
  - embeddings and query vectors;
  - credentials (user, password, connection settings);
  - **the text of ClickHouse error messages.** They can echo values, e.g. `Cannot parse input: '…'`.

  SQL text is logged at DEBUG as sent. The SDK's own SQL never holds a value (values are always bound). Caller SQL is the caller's own text: if they interpolate values into it, against the README's advice, those values show up at DEBUG. That's documented.
- **Correlation.** Every statement carries a generated `query_id` (a UUID4), sent as the `query_id` setting.
  - Verified on clickhouse-connect 1.14.0 and server 25.8.33.6: it's honoured by `query`, `command` and `insert` (including under `readonly=2`), recorded in `system.query_log`, and echoed in the result summary.
  - `QueryResult.stats["query_id"]` returns it, so a caller can find the statement in `system.query_log`.
  - It's generated in the transport, the single I/O seam.
- **Structured fields.** Every record carries `extra` fields with a `chai_` prefix, which avoids clashes with `LogRecord` attributes: `chai_op`, `chai_query_id`, `chai_elapsed_ms` and `chai_rows`, whichever apply. Plain handlers ignore them; JSON log pipelines get them for free.
- **Logging never changes behaviour.** Results are identical with logging off and with `chai` at DEBUG.
  - A standard handler whose output fails (a full disk, a closed stream) is contained by `logging` itself (`Handler.handleError`), so it can't change a result or raise into the caller.
  - A custom handler whose `emit()` raises is the application's bug and propagates, as it would from any library that logs.
  - With DEBUG off, the per-statement cost is mostly generating the `query_id` (`uuid4`, ~1.6 µs), plus copying the settings and summary: about 3.7 µs per statement in all (plan 004, Departures).

## Flagged concerns (design-stage risks, with owner decisions)

| Concern | Area | Decision |
|---|---|---|
| SQL injection through identifiers or values | Security | Identifiers are allow-listed and quoted; values are always bound server-side; no raw `where=` in search. |
| An LLM agent running destructive SQL through `query()` | Security | `readonly=2` by default; opting out is explicit. |
| Silent data corruption from type guessing | Data integrity | No string parsing; every widening becomes an `InferenceDecision`; `on_conflict="error"` for callers who'd rather fail than guess. |
| Partial writes on chunked inserts | Data integrity | Not atomic, and documented as such; `IngestError.rows_written` says what landed. |
| Unbounded results reaching a token-limited caller | Product | Row, block, token and cell limits, with explicit truncation fields. |
| Search cost on large tables | Performance | Exact brute force in v1; an ANN index is listed as next. |
| Token count is a heuristic | Product | Pluggable `token_counter`; documented as a heuristic. |
| Sensitive data in logs (values, embeddings, credentials, server error text) | Security | Logging contract above: names, counts, codes and `query_id` only; never values. Proven by a negative `caplog` test at DEBUG. Proposed as AGENTS.md invariant 10. |
