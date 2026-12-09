# Plan 003: fix the v1 review findings

> **Status:** done. Accepted and committed by the code owner as `13584ee` (one commit rather than the three proposed below), including N3b. Reads [intent 003](../intents/003-v1-review-fixes.md)
> and the spec diffs in `docs/specs/{ingest,query,search}.md`. Findings and dispositions:
> [plan 001, Review log](001-sdk-v1.md#review-log).

## Approach per finding

| # | Fix | Files |
|---|---|---|
| R1 | Keep the canonical text conversion for `String` columns and report it. `validation.non_text_types(records, schema)` returns, per `String`/`Nullable(String)`/`Array(...String...)` column, the Python types of the non-text values (`str`/`bytes` don't count). The existing-table path adds one WARNING decision per such column. The new-table path doesn't need it: inference already warns about the same columns. | `schema/validation.py`, `ingest.py` |
| R2 | Pass-through columns get a `PassThrough(shape)` schema entry (new, in `schema/validation.py`). `types.passthrough_shape()` derives the shape from the outer type string: `nullable` -> `None`, `array` -> `[]`, `map` -> `{}`, `required` -> the same `RowError` as typed columns. A bare `None` entry keeps its old meaning (unknown, nullable). Shapes: `nullable` (`Nullable`, `Variant`), `array` (`Array`, geo aliases), `map` (`Map`, `JSON`), `omit_only` (`Dynamic`), `required` (everything else); `SimpleAggregateFunction(f, T)` follows `T`. ~~**Departure:** apply the shape to columns absent from every record too.~~ **Reverted** after two reviews found regressions from it (RV1, RV5): pass-through columns absent from every record are left to the server, as at HEAD. | `schema/types.py`, `schema/validation.py`, `ingest.py` |
| R3 | One shared helper, `chai._values.to_builtin()` (duck-typed `.tolist()`, never on a `Mapping`/`bytearray`). Inference already did this privately and now uses the helper. Validation applies it to top-level values and to array elements (the all-`float` fast path is unchanged). `search._validate_vector` applies it per element. | `_values.py` (new), `schema/inference.py`, `schema/validation.py`, `search.py` |
| R4 | List-level `_Stats` record whether `array('f', values)` changes any value (`f32_inexact`) or overflows to `inf` (`f32_overflow`); NaN counts as unchanged. Embedding resolution: overflow -> `Array(Float64)` + INFO; inexact -> `Array(Float32)` + **WARNING**; exact -> `Array(Float32)` + INFO (reason text unchanged). | `schema/inference.py` |
| R5 | `_to_text` (the `String` converter) checks that non-ASCII output encodes as UTF-8, and raises `_Reject` naming the code point index otherwise. `FixedString` gets the same message. | `schema/validation.py` |
| R6 | Docs only: a query spec "Limitation" bullet, and the README Query section. | `docs/specs/query.md`, `README.md` |
| N1 | `CLICKHOUSE_SECURE`: `1/true/yes/on` -> True; `0/false/no/off/""` -> False; anything else -> `ConfigurationError`. | `config.py` |
| N2 | Docs only: the README says unknown `columns` are listed together and unknown `filters` are reported one at a time. | `README.md`, `docs/specs/search.md` |
| N3 | After introspection: `_check_norm(values, elem)` squares in the column's precision (Float32 via `array('f')`). If all squares are 0 -> `SearchError` (underflow); if the sum is `inf` or > Float32 max -> `SearchError` (overflow). Both cases were measured on 25.8 (see Proof). **The overflow half is a new finding**, made while writing N3's test: every distance becomes 1.0, so the ranking is silently arbitrary. | `search.py` |
| N4 | Docs only: the ingest spec gives the canonical text forms (bools as JSON `true`/`false`). | `docs/specs/ingest.md` |
| N5 | `run_query`: `max_rows` must be an `int` >= 1, and `max_tokens`/`max_cell_chars` an `int` >= 1 or `None`, `bool` rejected; otherwise `ValueError`. | `query.py` |

## Order

1. Intent, spec diffs, this plan (this commit set's docs).
2. **Failing tests only**: run them, and record that they fail for the expected reason (Proof, "Red").
3. Fixes, one finding at a time, each turning its tests green.
4. README: empty "Open issues", reword the claims, update "What I'd build next" item 1. AI workflow log entry.
5. `make check`, `make test-matrix`, `make quickstart`, `make example`; then the verifier and reviewer subagents.

Proposed commits (after the code owner accepts): (a) docs: intent, specs, plan; (b) failing tests; (c) fixes, README and log.

**No parallel agents:** the findings share `validation.py`, `ingest.py` and `search.py`.

## Tests whose expectations change with the spec (not to make a fix pass)

- `tests/unit/test_inference.py::test_embedding_detected` asserted INFO for `[0.1, 0.2, 0.3]`, which Float32 rounds. That is the INFO the spec now rules out (R4). Its input becomes Float32-exact values, so it still proves detection and the INFO reason. The rounded case moves to a new WARNING test.
- `tests/unit/test_inference.py::test_error_mode_allows_info_decisions[values4]`: same reason. It asserted that the embedding `[[0.1, 0.2], [0.3, 0.4]]` passes `on_conflict="error"`. Its input becomes Float32-exact; the rounded case is now `test_on_conflict_error_rejects_rounded_embedding`. (Found when the R4 fix ran, not up front.)
- `tests/unit/test_search.py::test_large_values_fine_for_float64_column`: its vector `[1e300, 1, 0]` overflows when squared in Float64. On 25.8 that makes every distance 1.0 (identical, orthogonal and opposite rows alike; measured), so the test pinned a silently wrong result that FakeTransport couldn't show. Its input becomes `1e150`, which keeps the test's purpose (values beyond Float32 are accepted on a Float64 column). **This depends on the code owner accepting the overflow half of N3, which the review didn't triage.** If it's declined, revert the overflow check and this edit together.

## Risks

| Risk | Mitigation |
|---|---|
| R1 adds a warning to ingests that used to be quiet | Only on existing tables, only for non-text values; one decision per column |
| R4 adds a warning to most embedding ingests (JSON/f64 embeddings round) | Honest per invariant 6; the reason says how to avoid it; Float32-native input stays INFO |
| R4's per-list `array('f')` slows down inference | C-level conversion and comparison; the Python loop stops at the first rounded value unless an `inf` appears. Measured (best of 3, `scratchpad/bench.py`): `infer_schema` on 5,000 × 1,536 random floats takes 1.38 s at HEAD and 1.57 s now (+14%; it was +40% before RV2). `validate_records` on 100k mixed rows goes from 0.18 s to 0.21 s (numpy conversion per `Array(String)` element). |
| R5's UTF-8 check slows down String validation | `isascii()` fast path; encode only non-ASCII strings |
| R2 changes what a pass-through column accepts | **This was wrong at first:** the reviewer found that `JSON`/`Variant`/`Dynamic` accept NULL without a `Nullable` wrapper, and they were rejected. Fixed (Review log, RV1); the shapes are now measured per type on 25.8 |
| FakeTransport hides driver behaviour (AGENTS.md) | R2, R4, R5 and N3 each get an integration test against ClickHouse 25.8 |

## Proof

| Finding | Unit test (FakeTransport / pure) | Integration test (ClickHouse 25.8) |
|---|---|---|
| R1 | `test_ingest.py::test_non_text_values_into_existing_string_columns_warn`, `::test_text_values_into_existing_string_columns_are_quiet`; `test_validation.py::test_non_text_types_per_column` | `test_ingest.py::test_non_text_into_existing_string_column_is_stored_and_warned` |
| R2 | `test_ingest.py::test_missing_value_in_required_passthrough_column_is_row_error`, `::test_passthrough_columns_absent_from_every_record_are_omitted`, `::test_null_capable_passthrough_types`; `test_validation.py::test_passthrough_entry_follows_nullability`, `::test_passthrough_omit_only_rejects_explicit_and_partial_none`; `test_types.py::test_passthrough_shape` | `test_ingest.py::test_missing_ipv4_is_a_row_error_not_zero_address`, `::test_null_capable_passthrough_columns_on_the_server`, `::test_server_filled_passthrough_columns` |
| R3 | `test_validation.py::test_numpy_like_scalars_are_converted`; `test_ingest.py::test_numpy_like_embedding_round_trips_through_inference_and_validation`; `test_search.py::test_numpy_like_scalar_elements_accepted`, `::test_numpy_like_bool_element_still_rejected`; `test_inference.py::test_numpy_like_float32_elements_are_exact` | — (no driver involvement). Manual check with real numpy 2.x (`uv run --with numpy`), see Green |
| R4 | `test_inference.py::test_error_mode_allows_info_decisions[values4]` (input changed, see above), `::test_embedding_rounded_by_float32_warns`, `::test_embedding_with_ints_beyond_float32_precision_warns`, `::test_embedding_nan_is_not_reported_as_rounding`, `::test_embedding_beyond_float32_range_is_float64`, `::test_on_conflict_error_rejects_rounded_embedding`, `::test_embedding_detected` (input changed, see above) | `test_ingest.py::test_embedding_beyond_float32_range_round_trips` |
| R5 | `test_validation.py::test_lone_surrogate_is_row_error`, `::test_valid_non_ascii_strings_still_pass` | `test_ingest.py::test_lone_surrogate_is_row_error_and_creates_nothing` |
| N1 | `test_scaffold.py::test_secure_env_values`, `::test_secure_env_unrecognised_value_is_an_error` | — |
| N3 | `test_search.py::test_vector_norm_underflow_or_overflow_in_column_precision`, `::test_vector_norm_within_column_precision_is_accepted`, `::test_large_values_fine_for_float64_column` (input changed, see above) | `test_search.py::test_tiny_and_huge_vectors_raise_instead_of_wrong_hits` |
| N5 | `test_query.py::test_run_query_argument_validation` (new cases), `::test_numpy_like_int_limits_are_accepted` | — |
| R6, N2, N4 | docs: reviewer checks the README and specs against the code | — |

### Server measurements behind N3 (ClickHouse 25.8.33.6)

`cosineDistance(CAST([1.0, 0.5] AS Array(T)), q)`:
- **Float32:** `q = [1e-30, 1e-30]` gives `-inf` and `L2Norm` 0; `[1e-23, 1e-23]` gives `-inf`; `[1e-20, 1e-20]` gives 0.0513 (OK; the squares are subnormal, not 0); `[1e19, 1e19]` is OK; `[1e20, 1e20]` gives **1.0**, with `L2Norm` inf.
- **Float64:** `[1e-200, 1e-200]` gives `-inf`; `[1e-160, 1e-160]` is OK; `[1e200, 1e200]` gives **1.0**. With `[1e300, 1, 0]` against `[1,0,0]`, `[0,1,0]` and `[-1,0,0]`, all three get 1.0.
- **Stored row** `[1e20, 1e20]` (Float32) against `q = [1, 1]` gives 1.0, where 0 is expected: see the Review log, S1.

### Red (failing tests before the fixes)

`uv run pytest -q`, with the tests from step 2 and no fix yet: **53 failed, 780 passed** (780 = the 763 v1 tests, plus 17 new guards that already pass: no-false-positive and boundary cases, the Float32-exact `test_embedding_detected`, and NaN). Each failure is for the expected reason:
- `ImportError` for the new `passthrough_shape`, `PassThrough` and `non_text_types`.
- `DID NOT RAISE` (`ValueError`, `ConfigurationError`, `SearchError`, `RecordValidationError`, `SchemaInferenceError`).
- INFO where WARNING was expected, and `Array(Float32)` where `Array(Float64)` was expected.
- `expected Float32, got F32` (the numpy-like scalar).
- `vector[0] is _NpScalar`.
- Live: `IngestError: 'NoneType' object cannot be interpreted as an integer` (Int128 `None`) and `IngestError: 'utf-8' codec can't encode character '\ud800'`, after `CREATE TABLE`.

### Green

- `make check`: `All checks passed!` · `Success: no issues found in 16 source files` · **853 passed** (756 unit, 97 integration, against ClickHouse 25.8 in Docker).
- `make test-matrix`: `756 passed, 97 deselected`, four times (3.10–3.13).
- `make quickstart` / `make example`: run clean. The ingest report now has a second warning: `embedding: embedding detected, dim=64, stored as Float32: values are rounded to ~7 significant digits (...)`. The sample embeddings are rounded to 6 decimals, so they aren't exact in Float32; that's R4 working as intended.
- Real numpy (`uv run --with numpy`, not a project dependency):
  - `list(float32 ndarray)` embeddings infer `Array(Float32)` with INFO.
  - float64 `[0.1, 0.2]` gives WARNING.
  - `np.float64`/`np.int64`/`np.bool_` values insert into an existing table.
  - `search` accepts both `list(ndarray)` and `ndarray`.

## Review log

### 2026-12-09: verifier (fresh context): PASS

It reproduced the Red run exactly at HEAD (53 failed, 780 passed) in a scratch worktree, and confirmed that 95 integration tests ran (not skipped). Two cosmetic Proof gaps are now fixed: `test_error_mode_allows_info_decisions[values4]` was missing from the Proof table, and the Red reasons now also cover `out of range for Float32` (R4 live) and a raw `TypeError` (N5).

### 2026-12-09: reviewer (fresh context, REVIEW.md): 1 Important, 3 nits

| # | Severity | Finding | Disposition (by the coordinator, pending the code owner) |
|---|---|---|---|
| RV1 | Important | R2 treated every pass-through type without `Nullable(`/`Array(`/`Map(` as required, so `JSON`/`Variant`/`Dynamic` columns that worked at HEAD were rejected. A regression introduced by this change. | **Fixed**, failing tests first (10 red, each for the expected reason). Probing it found a driver bug: a `None` in `Dynamic` is stored as the string `'NULL'` (at HEAD too). Hence the `omit_only` shape. |
| RV2 | Nit | The per-list Float32 loop made inference of rounded embeddings about 40% slower | **Fixed**: early exit; now +14% (see Risks) |
| RV3 | Nit | The README/spec surrogate claim was too broad: pass-through `Map(String,String)` still fails at insert | **Docs**: the claim is scoped to validated types |
| RV4 | Nit | `_check_limit` rejected `numpy.int64` (accepted at HEAD) | **Fixed**: `operator.index`, failing test first |

### 2026-12-09: reviewer re-review of RV1–RV4 (fresh context): 1 Important, 1 pre-existing, 1 nit

| # | Severity | Finding | Disposition (by the coordinator, pending the code owner) |
|---|---|---|---|
| RV5 | Important | Still the RV1 class: geo aliases (`Ring`, `Polygon`, …), `SimpleAggregateFunction(f, Nullable(T))` and `AggregateFunction` are filled safely by the server when omitted, but were rejected (regression vs HEAD) | **Fixed at the root**, failing tests first (11 red). The "absent from every record" departure is reverted, so pass-through columns go back to HEAD's behaviour there. Shapes: geo -> array; `SimpleAggregateFunction` follows its inner type. A name list can't be complete, so it's now only consulted for values missing from *some* records, which at HEAD failed in the driver or stored zeros. |
| RV6 | Pre-existing | README said a missing `JSON` value becomes `None`; the server stores `{}` | **Fixed**: `JSON` is the `map` shape (chai sends `{}`); README and spec say `{}`. One of this change's own uncommitted test expectations followed. |
| RV7 | Nit | `Object` in the NULL-capable list wasn't measured (it needs an experimental setting, and the driver fails on it) | **Fixed**: removed |

The re-review also confirmed: the `Dynamic` driver bug (D1), RV2's early exit (0 mismatches against a brute-force reference on 30,000 random lists), RV3's wording, and RV4.

### New findings made during 003 (not in the v1 review; for the code owner to triage)

| # | Severity | Finding | Status |
|---|---|---|---|
| N3b | Important | The query vector's squared norm overflowing the column's float type makes every distance 1.0 (arbitrary ranking, no error). Same function and root cause as N3. | **Fixed in this change; accepted with 13584ee**. It needed one v1 test's input changed (see "Tests whose expectations change"). |
| D1 | Pre-existing | clickhouse-connect stores a `None` in a `Dynamic` column as the string `'NULL'` (`isNull` = 0). | **Guarded**: ingest rejects it (RV1) and omitting the column gives a real NULL. Worth reporting upstream. |
| S1 | Pre-existing | A *stored* embedding whose norm overflows (e.g. `[1e20, 1e20]` in Float32) scores 0 whatever its direction. Likely fix: `AND isFinite(L2Norm(emb))` in the WHERE, plus a note. | **Not fixed**: documented in the README and the search spec. Proposed for a follow-up change. |
