# Intent 004: a logging contract

> **Status:** accepted by the code owner on 2026-12-09, including the proposed answers to the open
> questions (to be confirmed in the spec, where `query_id` support must be verified). Raised by the code owner on
> 2026-12-09 ("there is no logging in the code"). Next stages: the spec diff
> (`docs/specs/architecture.md`, plus one line per operation spec), then `docs/plans/004-logging.md`.

## Problem

The SDK is almost silent, and the little it logs isn't specified as a contract:

- **What exists:**
  - A `NullHandler` on the `chai` logger (`src/chai/__init__.py`).
  - One `chai.ingest` WARNING per lossy inference decision (`src/chai/ingest.py`), covered by a single `caplog` test and one line in `docs/specs/ingest.md`.
- **What's missing:** `query`, `search` and the transport log nothing. An application developer whose agent misbehaves can't see:
  - which SQL actually ran, with which settings, or how long it took;
  - that a result was truncated, or why;
  - that `ingest` created or dropped a table;
  - which insert chunk failed;
  - which dimension the search probe found.

  The only way to find out today is a debugger or ClickHouse's `system.query_log`. The README lists this gap under "No observability hooks".
- **It's a security surface.** Without a written contract, the first ad-hoc `logger.debug(params)` would leak row values, embeddings or credentials into application logs. REVIEW.md's security pass already lists "sensitive data in logs or exception messages" as a defect class.

## Proposed outcome

A written logging contract in the architecture spec, implemented and tested across all three operations:

1. **Library etiquette.**
   - Keep the `NullHandler`. Never configure handlers, levels or formatters; that's the application's choice.
   - One logger per module: `chai.ingest`, `chai.query`, `chai.search`, `chai.transport`.
   - Lazy `%` formatting, so a disabled level costs almost nothing.
2. **Levels with fixed meanings.**
   - **DEBUG, the operational trail:**
     - SQL text;
     - parameter *names* and bound types;
     - settings sent;
     - elapsed time and rows returned;
     - truncation reason;
     - the search dimension probe;
     - insert chunk boundaries.
   - **INFO, state changes only:** DDL issued (`CREATE TABLE`, `DROP TABLE`) and rows written per ingest.
   - **WARNING:** lossy or surprising decisions, i.e. today's `InferenceDecision` warnings, unchanged.
   - **No ERROR logging of exceptions the SDK raises.** The `ChaiError` is the report; logging it and raising it would report every failure twice.
3. **Never log values.** No parameter values, row or cell data, embeddings, or connection credentials, at any level. SQL text is logged as written by the caller or built by the SDK, which never contains bound values (invariant 2).
4. **Discoverable.** One README paragraph saying which loggers exist and how to switch on `chai` DEBUG output.

**Success:**
- `caplog` tests prove each level per operation, and prove that nothing is emitted when the application hasn't configured logging.
- A negative test proves that parameter values, row data, embeddings and the password never appear in any record at any level.
- `make check`, the matrix and both examples stay green. Example output is unchanged when logging is unconfigured.

## Affected users and systems

- **SDK users** who enable logging. Users who don't enable it see no change.
- **Code:** `query.py`, `search.py`, `ingest.py`, `transport.py`, and a small shared helper if the spec calls for one. No public API change (`chai.__all__` unchanged).
- **Docs:** `docs/specs/architecture.md` (new "Logging" section), one line in each of `ingest.md`, `query.md` and `search.md`, the README, and AGENTS.md invariants if a new invariant ("never log values") is adopted.

## Constraints

- No new runtime dependency: stdlib `logging` only, so no `structlog` and no OpenTelemetry.
- Python 3.10, and the AGENTS.md invariants.
- Logging must never change behaviour. A failing handler, or a logger set to DEBUG, must not alter results, raise, or measurably slow the hot paths. The existing performance tests are the guard.
- Values are never formatted into log messages, even at DEBUG.

## Open questions

- **`query_id` correlation.** Should every statement carry a generated `query_id`, logged at DEBUG and exposed on `QueryResult.stats`, so a log line can be matched to `system.query_log`? *Proposed: yes, if the driver lets us set it per call.* That has to be verified against clickhouse-connect and the 25.8 server in the spec stage, not assumed.
- **SQL text at DEBUG.** Caller SQL can contain literals the caller interpolated themselves, against the README's advice. *Proposed: log it anyway at DEBUG.* It is the caller's own text, and DEBUG is opt-in. Alternatives: truncate it to N characters, or log only a hash.
- **Event shape.** Plain messages, or also `extra={...}` fields (e.g. `chai_op`, `elapsed_ms`, `rows`) for structured log pipelines? *Proposed: plain messages plus `extra` fields*, which costs nothing for plain handlers.
- **Invariant.** Should "never log values" become AGENTS.md invariant 10? *Proposed: yes.*
- **Out of scope:** metrics, tracing and an observability hook API. Those stay on the README roadmap.
