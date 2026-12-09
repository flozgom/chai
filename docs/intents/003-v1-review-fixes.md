# Intent 003: fix the v1 review findings

> **Status:** accepted by the code owner on 2026-12-09 and built (committed as `13584ee`). Scope comes from the code owner's
> triage in [plan 001, Review log](../plans/001-sdk-v1.md#review-log) (R1–R6, N1–N5).
> **Ordering:** intent 002 proposed doing the workflow controls first. On 2026-12-09 the code
> owner asked for these fixes first: open correctness bugs weigh more on the submission than
> the controls do. 002 was built afterwards (`310a210`).

## Problem

The first fresh-context review of v1 found bugs that break the SDK's own contract:

- **Silent decisions.** Existing `String` columns take dicts, bools and floats with no
  `InferenceDecision` (R1). The Float64 → Float32 embedding narrowing is lossy, but it's reported
  as INFO (R4). Both break invariant 6.
- **Failures after a write.** A missing value in an unvalidated type (`Int128`, `Enum8`, `IPv4`, …)
  either fails inside the driver as an `IngestError`, or, for `IPv4`, is silently stored as `0.0.0.0` (R2).
  A lone surrogate in a string passes validation, then fails the insert after the table has been
  created (R5). Invariant 7 promises that bad rows are collected before anything is written.
- **The SDK rejects its own choices.** numpy-style scalars are inferred, then rejected by
  validation and by `search` (R3). An embedding with values beyond the Float32 range gets
  `Array(Float32)` inferred and is then rejected (R4).
- **Search fails quietly.** A query vector whose squared norm underflows in the column's
  precision returns no hits instead of an error (N3).
- **Arguments.** `CLICKHOUSE_SECURE=ture` silently means plaintext (N1). `max_rows=None` gives a
  bare `TypeError` (N5).
- **Docs that don't match the code:** R6, N2 and N4.

Two README claims are false today ("validation is strict"; unknown filter names "listed together").

## Proposed outcome

- Every fix starts with a failing test that's committed before the fix (AGENTS.md, bug fixes).
  Anything that depends on the driver or the server also gets an integration test.
- R1, R2, R3, R4, R5, N1, N3 and N5 are fixed in code. R6, N2 and N4 are fixed in the README and specs.
- The README's "Open issues" list is emptied, and the claims it flagged are true again (or reworded to be true).

**Success:**
- `make check` and `make test-matrix` pass.
- Each finding has a test that failed before its fix and passes after.
- The quickstart and the example still run.

## Affected users and systems

- **SDK users:** `ingest` into existing tables and of embeddings, `search`, `query` arguments, and `ClientConfig.from_env`.
- **Visible behaviour changes:**
  - New WARNING decisions: R1, and R4 when Float32 rounding changes values.
  - Rows that used to fail at insert time, or were stored wrong, become `RowError`s (R2, R5).
  - New `SearchError`s for vectors that underflow (N3).
  - A new `ConfigurationError` for unrecognised `CLICKHOUSE_SECURE` values (N1).
  - `on_conflict="error"` now rejects a batch whose embeddings lose precision in Float32.
- **Not affected:** the public API names (`chai.__all__`) and the runtime dependencies.

## Constraints

- AGENTS.md invariants. Python 3.10. One runtime dependency, so numpy is duck-typed (`.tolist()`) and never imported.
- No SQL parsing (R6 stays a documented limitation).
- No change to the shape of the result types.
- Agent evals (README roadmap item 1, "`make evals`") are **out of scope**. They need a model API and a design of their own.

## Open questions

- R1: reject non-string values in existing `String` columns, or store them with a WARNING?
  *Proposed: store with a WARNING*, the same as the new-table path. See the ingest spec.
- R4: always WARNING, or only when narrowing actually changes a value?
  *Proposed: only when it changes a value*, so float32-native embeddings (numpy `float32`) stay usable with `on_conflict="error"`.
