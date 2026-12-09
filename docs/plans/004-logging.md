# Plan 004: a logging contract

> **Status:** accepted by the code owner on 2026-12-09; building. Reads [intent 004](../intents/004-logging.md)
> and the accepted spec diff (`39eda07`): `docs/specs/architecture.md` "Logging", plus one bullet
> each in `ingest.md`, `query.md` and `search.md`.

## Design in one paragraph

All statement-level logging and the `query_id` live in **one wrapper, `LoggingTransport`**, in
`src/chai/transport.py`. It wraps any `Transport`, and `Client` always wraps the transport it gets
(real or fake), so every statement passes through it. For each call it:

1. generates a UUID4 `query_id` and puts it in `settings`;
2. logs one DEBUG line before and one after (`chai.transport`);
3. stamps `summary["query_id"]` on the `RawResult`.

The real transport stays a dumb pass-through that never logs. Because the wrapper sits above the
fake too, everything it does is unit-testable with `FakeTransport`. The operations add only their
own outcome lines (`chai.query`, `chai.search`, `chai.ingest`).

## Files and order

| # | File | What |
|---|---|---|
| 1 | `tests/conftest.py` | `FakeTransport.command` and `.insert` accept an optional `settings`, recorded in `Call.settings`. That's a test-fixture change to match the Protocol, not a test-expectation change. |
| 2 | `tests/unit/test_logging.py` (new), `tests/integration/test_logging.py` (new) | The Proof tests below, written first. Run them red and record the reasons. |
| 3 | `src/chai/transport.py` | (a) `Transport.command` and `.insert` gain `settings: Mapping[str, Any] \| None = None`; `ClickHouseConnectTransport` passes it to the driver for `command` and `insert`. (b) New `LoggingTransport(inner)`, described below. |
| 4 | `src/chai/client.py` | `self._transport = LoggingTransport(transport or ClickHouseConnectTransport(config))`. |
| 5 | `src/chai/query.py` | `_stats` copies `summary["query_id"]` when present. `run_query` logs one `chai.query` DEBUG line: rows returned, `truncated`, reason. |
| 6 | `src/chai/search.py` | `chai.search` DEBUG for the probed dimension (or "no non-empty embedding"), the hit count, rows dropped for a non-finite distance, and the filter **column names**. |
| 7 | `src/chai/ingest.py` | `chai.ingest`: INFO `CREATE TABLE` issued (table, column count); INFO `DROP TABLE` issued; INFO `wrote N of M rows (K rejected)` per call; DEBUG `chunk i/n: R rows` per chunk; WARNING decisions unchanged. |
| 8 | `AGENTS.md`, `README.md` | Invariant 10, "Never log values (parameter values, rows, embeddings, credentials, server error text); names, counts, codes and `query_id` only." README: a short "Logging" paragraph under Quickstart (which loggers exist, and how to turn on `chai` DEBUG), the `stats` sentence in Query, and "No observability hooks" rewritten to say what now exists. |
| 9 | `docs/plans/004-logging.md`, `docs/AI_WORKFLOW.md`, spec headers | Proof results; drop "proposed" from the four spec headers. |

**`LoggingTransport` details:**
- **Pass-through:** `query`, `command` and `insert` take a copy of `settings` with `query_id` added, so a caller's settings dict is never mutated. `close()` delegates.
- **Before** (DEBUG): `"%s %s: %s | params=%s | settings=%s"`, with the kind, the `query_id`, the SQL text, the sorted parameter **names**, and the settings minus `query_id`. For `insert`: table, column names, and row count instead of SQL and params.
- **After** (DEBUG): `"%s %s: ok in %.1f ms, %d rows"`, with elapsed from `time.perf_counter`. Rows means rows returned for `query` and rows sent for `insert`, and is omitted for `command`.
- **Failure:**
  - On `QueryError`, a DEBUG line with the `query_id`, `exc.code`, and the error **name** parsed from the trailing `(NAME)` of the message, then re-raise unchanged.
  - On any other `ChaiError` (e.g. connection), DEBUG with the class name only.
  - Never the message text. Never ERROR.
- **Result:** `RawResult` is frozen, so the wrapper returns `dataclasses.replace(raw, summary={**raw.summary, "query_id": qid})`.
- **Structured fields:** every record gets `extra={"chai_op": kind, "chai_query_id": qid, ...}`, plus `chai_elapsed_ms` and `chai_rows` on the "after" line.
- **Cost:** the parameter-name and settings formatting is guarded by `logger.isEnabledFor(logging.DEBUG)`.

**Order:** 1 → 2 (red) → 3, 4 → 5, 6, 7 → 8, 9. One agent, no parallelism: the steps share `conftest.py` and `transport.py`.

## Risks

| Risk | Mitigation |
|---|---|
| A value leaks through a path nobody thought of (an SDK SQL string building in a literal, an `extra` field, an exception repr) | A negative test at DEBUG with sentinel values in every input channel, asserting each sentinel is absent from both `getMessage()` and every `extra` attribute of every record (Proof 4). Invariant 2 already forbids values in SDK SQL. |
| Changing the Protocol (`settings` on `command`/`insert`) breaks the real driver call | Integration Proof 7 runs `command` and `insert` through the real driver with a `query_id`, then finds both in `system.query_log` |
| The wrapper changes behaviour or results | Proof 5 compares results with logging off and at DEBUG; the whole existing suite runs through the wrapper |
| Logging slows hot paths | DEBUG formatting is guarded. The existing performance tests (`test_performance_100k_rows`, inference timing) must stay green, and one micro-check times 1,000 fake queries with logging off, at most +10% versus HEAD |
| `query_id` collisions | UUID4. Reusing a *finished* query's id was measured as accepted by 25.8, so even a collision wouldn't fail a statement |
| Two loggers emit the same event (transport and operation) | Fixed split: the transport logs *statements*, operations log *outcomes*. Proof 3 counts records per call. |

## Proof (each test is written first and run red)

**Unit (`tests/unit/test_logging.py`, FakeTransport through `Client`):**
1. **Silent by default.** A subprocess (`sys.executable -c`) runs an ingest that triggers a WARNING decision, using an inline fake transport and no logging configuration. Its stderr is empty. The `chai` logger's handlers are exactly one `NullHandler`.
2. **`query_id`.** Each of `query`, `command` and `insert` sends a fresh UUID4 `query_id` in `settings` (read from `fake.calls`), and ids are unique across calls. `client.query(...).stats["query_id"]` equals the id sent. The caller's settings dict isn't mutated.
3. **Levels per operation, at DEBUG:**
   - `query`: two `chai.transport` DEBUG lines and one `chai.query` DEBUG line; no INFO or above.
   - `search`: transport lines for the probe and the main query, plus `chai.search` DEBUG with the dimension and hit count.
   - `ingest`, new table: INFO `CREATE TABLE`, INFO `wrote N of M rows`, DEBUG per chunk.
   - `drop_table`: INFO.
   - A lossy decision: WARNING, unchanged.
   - Every record has the expected `chai_*` extras.
4. **Never values.** With `chai` at DEBUG, sentinels go through every channel:
   - parameter values (`{"v": "SENTINEL-PARAM"}`);
   - an inserted row value;
   - a filter value;
   - an embedding and a query vector with a distinctive float (`0.987654321`);
   - `ClientConfig(password="SENTINEL-PW")`;
   - a fake `QueryError` whose message contains `SENTINEL-ERR`.

   No record's `getMessage()` or extra values contain any sentinel. The failure line does carry the code and name.
5. **No behaviour change.** The same `query`, `search` and `ingest` calls with logging off and at DEBUG give equal results (excluding `stats["query_id"]`). A handler that raises doesn't make the call raise.
6. **No ERROR.** Across a failing query, a failing insert and a connection error, no record is ERROR or above. Each exception is re-raised unchanged (same object, same `__cause__`).

**Integration (`tests/integration/test_logging.py`, ClickHouse 25.8):**
7. **Correlation.**
   - `live_client.query(...)`: its `stats["query_id"]` appears in `system.query_log` after `SYSTEM FLUSH LOGS`.
   - An ingest into a new table logs `query_id`s for `CREATE TABLE` (`command`) and `INSERT` (`insert`), and both appear in `system.query_log` with matching query kinds.
8. **Never values against the real driver.** Proof 4's channels (except the password) on a live ingest, search and query, all at DEBUG: no sentinel appears.

**Gates:** `make check`, `make test-matrix` (Protocol and typing changed), `make quickstart` and `make example`, whose output must be unchanged because logging is off by default. Then `/gate`.

## Review log

(empty)
