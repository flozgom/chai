# Spec: architecture

> **Living spec**: describes how the SDK behaves *now*. Each change edits it in place, and the spec gate reviews that diff. History lives in `docs/intents/`, `docs/plans/` and git.
> Last changed by: [`002-workflow-controls`](../plans/002-workflow-controls.md) (Enforcement). Before that, [`001-sdk-v1`](../plans/001-sdk-v1.md): its v1 content was reconstructed after the fact from `docs/PLAN.md` (baseline commit `382eeea`). Statements were consolidated and corrected to match the code as built; the original wording is recoverable with `git show 382eeea:docs/PLAN.md`.
> Covers: ground rules, architecture, cross-cutting flagged concerns.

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
