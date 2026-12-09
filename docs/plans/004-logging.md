# Plan 004: a logging contract

> **Status:** done. Accepted by the code owner through `/gate` on 2026-12-09. Reads [intent 004](../intents/004-logging.md)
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

## Departures from the plan

- **`FakeTransport` records `query_id` in a field of its own (`Call.query_id`)**, not inside `Call.settings`.
  - The first wiring made 7 pre-existing tests fail: they assert the SDK's exact settings (`settings == {"readonly": 2}`, `settings is None`), and the wrapper's `query_id` had been mixed in.
  - The fix is in the **fixture**, so `Call.settings` keeps meaning "the settings the SDK chose". **No test expectation changed.**
  - One test-local fake subclass (`test_ingest.py::FailingOnSecondInsert.insert`) gained the new `settings` parameter in its signature. Its assertions are unchanged.
- **The performance budget was missed.** The target was ≤ +10% on 1,000 queries through a fake transport with logging off.
  - Measured as best of 7: the coordinator's runs gave HEAD 27.2–27.8 ms and the build 30.8–30.9 ms. The first gate's verifier measured **+13.7% to +14.0%**, and the second gate's verifier **+12.6% to +12.7%** (27.5–27.7 → 31.0–31.2 ms). **Take about +13% (12.6–14.0% across runs)**. The coordinator's "+11%, about 1 point over" understated it.
  - The first version was +15.8%. Calling `isEnabledFor` once per statement, skipping the timing when DEBUG is off, and building the `RawResult` directly cut it.
  - The remaining ~3.7 µs per statement is about 1.6 µs for `str(uuid.uuid4())`, plus copying the settings and summary.
  - A fork-safe faster id exists (`os.urandom(16).hex()`, hand-formatted as a UUID4: about 1.0 µs against 1.6 µs). It would still leave about +12%, so it isn't adopted. The coordinator's earlier claim that faster ids "risk collisions across forked workers" is only true for counters or private PRNGs, and is withdrawn as a general claim.
  - In absolute terms it's about 3.7 µs per statement, against a network round trip in milliseconds. Inference and validation benchmarks are unchanged (1.58 s and 0.21 s). **For the code owner to accept.**
- **Architecture spec wording made precise.** "A handler that raises is contained" is true for standard handlers whose output fails (`Handler.handleError`, proven by Proof 5 with a stream that raises). A custom `emit()` that raises propagates, as with any library that logs, and the spec now says so.
- **`search` logs a line when the probe finds no non-empty embedding**, which the plan didn't list.

- **After the first gate (Review log):**
  - the lossy-decision WARNING carries `chai_op`;
  - the wrapper closes the trail for *any* exception, named by class;
  - a partly failed ingest logs "wrote N of M rows, then chunk i/n failed" at INFO;
  - the `Transport` signature change is documented in the architecture spec.

  Each fix was red first (3 failures: no `chai_op` on the WARNING, no "failed" line for a `RuntimeError`, no rows-written line after a partial failure).

## Proof results (2026-12-09)

**Red** (tests written first, no implementation): **10 failed, 2 passed**.
- The failures were `KeyError: 'query_id'`, and missing transport and outcome records (`0 == 2`, `0 == 6`, `1 > 10`).
- The two that already passed are guards that hold today: silent-by-default (Proof 1) and the failing handler (Proof 5b).

**Green:**
- `make check`: `All checks passed!` · `Success: no issues found in 16 source files` · **873 passed** (853 + 20 new, integration included).
- `make test-matrix`: `774 passed, 99 deselected`, four times (3.10–3.13).
- `make quickstart`: output **identical to HEAD** (diffed), so logging is silent by default.
- `make example`: no traceback.

| Proof | Test | Result |
|---|---|---|
| 1 | `test_silent_when_the_application_configures_no_logging` (subprocess; and with the NullHandler stripped, `lastResort` prints the WARNING, showing the test isn't vacuous) | pass |
| 2 | `test_every_statement_gets_a_fresh_query_id`, `test_callers_settings_are_not_mutated` | pass |
| 3 | `test_query_logs_two_statement_lines_and_one_outcome`, `test_search_logs_dimension_hits_and_dropped`, `test_ingest_levels` | pass |
| 4 | `test_values_never_reach_the_logs` (sentinels in params, rows, filters, embeddings, query vector, password, server error text), `test_non_mapping_params_never_leak_values` (×3) | pass |
| 5 | `test_results_identical_with_logging_off_and_at_debug`, `test_a_failing_handler_does_not_change_the_call`, `test_debug_logging_never_turns_bad_input_into_a_different_error` | pass |
| 6 | `test_failures_log_debug_only_and_reraise_the_same_exception`, `test_non_chai_exception_from_inner_transport_still_closes_the_trail`, `test_partial_ingest_failure_logs_rows_written`, `test_driver_side_query_error_without_code_is_named_by_class`, `test_every_ingest_call_logs_its_outcome_with_consistent_counts` | pass |
| 7 | `integration/test_logging.py::test_logged_query_ids_are_in_system_query_log` (Select / Create / Insert kinds match) | pass |
| 8 | `integration/test_logging.py::test_values_never_reach_the_logs_with_the_real_driver` | pass |

## Review log

### 2026-12-09: first `/gate` run

**Verifier: PASS.** It reproduced the red run exactly (10 failed, 2 passed) at HEAD. It measured the performance cost at **+13.7% to +14.0%**, not the plan's +11%. **Reviewer: 1 Important, 5 nits.** Every finding was in code or claims the coordinator had just written, so the change went back to build.

| # | Severity | Finding | Disposition |
|---|---|---|---|
| L1 | Important | The lossy-decision WARNING had no `chai_*` extras, breaking the spec's "every record carries `chai_` fields" | **Fixed**, red first |
| L2 | Nit | A non-`ChaiError` from the inner transport left a "before" line with no "failed" line | **Fixed**: any exception closes the trail, named by class only; red first |
| L3 | Nit | A partly failed ingest logged no rows-written line | **Fixed**: INFO "wrote N of M rows, then chunk i/n failed"; red first |
| L4 | Nit | The fork-collision argument against faster ids was too broad; `os.urandom` is fork-safe and ~0.6 µs cheaper | **Departure corrected**: claim withdrawn; still ~+12% with it, so `uuid4` kept; the budget miss (about +13%) is for the owner |
| L5 | Nit | The `Transport` signature change was undocumented; `models.py` comment stale; "only cost" wording loose | **Fixed** (architecture spec Architecture section; comment; wording) |

### 2026-12-09: second `/gate` run

**Verifier: PASS.** It re-measured the cost at +12.6% to +12.7%, so the plan's "~+14%" was reworded to "about +13% (12.6–14.0%)". **Reviewer: 1 Important, 4 nits.** All were in the coordinator's code or docs, so the change went back to build. Each code fix was red first (3 failures).

| # | Severity | Finding | Disposition |
|---|---|---|---|
| L6 | Important | At DEBUG only, `sorted(params)` raised a bare `TypeError` for mixed-type keys, so logging changed behaviour and broke invariant 4 | **Fixed**: `sorted(map(str, ...))`; test compares WARNING and DEBUG |
| L7 | Nit | A `QueryError` with no code printed "ClickHouse error None (…)", and a driver message's trailing `(NAME)` was logged | **Fixed**: code and name only when `code` is set, otherwise the class name |
| L8 | Nit | An empty batch into an existing table logged no outcome line | **Fixed**: "wrote 0 of 0 rows (0 rejected)" |
| L9 | Nit | M in "wrote N of M" meant received rows on success but valid rows on failure, and the failure line had no rejected count | **Fixed**: both lines use rows received, and both include "(K rejected)" |
| L10 | Nit | README "never adds handlers" contradicted the `NullHandler` | **Fixed** |

### 2026-12-09: third `/gate` run

**Verifier: PASS.** **Reviewer: 1 Important, 0 pre-existing, 0 nits.** It confirmed L6–L10 and made a full pass over every expression evaluated only at DEBUG.

| # | Severity | Finding | Disposition |
|---|---|---|---|
| L11 | Important | "Names only" held only for a `Mapping`. A list of `(name, value)` pairs, which the driver accepts, was logged verbatim at DEBUG, values included (breaking invariant 10) | **Fixed**, red first (3 sentinel leaks reproduced): a non-mapping is logged as its type only (`params=<list>`) |


### 2026-12-09: fourth `/gate` run, accepted by the code owner

**Verifier: PASS.** **Reviewer: 0 Important, 2 pre-existing, 1 nit.**

| # | Severity | Finding | Disposition |
|---|---|---|---|
| L12 | Pre-existing | With `extra_columns="ignore"`, an extra record key is logged verbatim at WARNING: unvalidated, `str()` of non-str keys, no length cap | **Deferred**: outside the take-home scope (code owner, 2026-12-09); disclosed in README "Open issues". The fix would be to escape with `%r` and cap the length |
| L13 | Pre-existing | A non-str table name raises a bare `AttributeError` from `table.split(".")` (invariant 4) | **Fixed** after an initial deferral (code owner, 2026-12-09): `_sql.check_table_name` guards `quote_table` and `split_table`, so `InvalidIdentifierError` is raised before any I/O. 10 tests in `tests/unit/test_scaffold.py` were red first (`AttributeError`/`TypeError`), then green |
| L14 | Nit | `_param_names` calls `str()` on non-str Mapping keys | **Deferred**: outside the take-home scope (code owner, 2026-12-09); disclosed in README "Open issues" |
| — | Departure | Performance budget ≤ +10% missed at about +13% (12.6–14.0%), ~3 µs per statement | **Accepted by the code owner** |

### 2026-12-09: L13 follow-up `/gate` run, accepted by the code owner

**Verifier: PASS.** `make check` 883 passed; `make test-matrix` 784 passed ×4; red first reproduced at HEAD in a worktree (10 failed: `AttributeError` ×8, `TypeError` ×2). **Reviewer: 0 Important, 0 pre-existing, 5 nits.**

| # | Severity | Finding | Disposition |
|---|---|---|---|
| L13-R1 | Nit | The message echoes `repr(name)`, so its length is unbounded and a custom `__repr__` runs | **Deferred**: consistent with the other identifier messages |
| L13-R2 | Nit | One test loops over three operations, so a `drop_table` regression hides the other two | **Deferred** |
| L13-R3 | Nit | Valid names and `str` subclasses passing the guard aren't pinned by a test | **Deferred**: existing tests cover plain `str` |
| L13-R4 | Nit | `docs/specs/architecture.md` doesn't mention the type check | **Deferred**: optional, nothing in the spec is false |
| L13-R5 | Nit | Test and fix are one commit, as in 004 | **Deferred**: the verifier reproduced red first |
