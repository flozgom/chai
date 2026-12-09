# Implementation plan

Working document for the take-home. The README is the deliverable; this file is the
scratch space where decisions are made before they are written up there.

## 0. Ground rules

- **Python 3.10+.** No `StrEnum`, `Self`, `tomllib`, or `except*`. `from __future__ import annotations` everywhere.
- **Driver: `clickhouse-connect`.** It's the official ClickHouse Python client. It talks HTTP on port 8123, so it works behind proxies and with ClickHouse Cloud, and it supports server-side parameter binding (`{name:Type}`). We don't need `clickhouse-driver`'s native protocol for this scope.
- **Real ClickHouse in Docker *and* a fake transport.** Everything SDK-specific (inference, validation, coercion, truncation, SQL building) is unit-tested against `FakeTransport`, so `pytest` passes without Docker. A smaller `integration` suite proves the SQL actually runs on a pinned ClickHouse version. That covers both halves of "real or mocked".
- **One runtime dependency.** Dev dependencies: pytest, pytest-cov, ruff, mypy.
- **Tooling: uv.**
  - Uses the `uv_build` backend, a PEP 735 `[dependency-groups]` dev group, and a committed `uv.lock` for reproducible installs.
  - `.python-version` is pinned to 3.10, the minimum supported version, so local development catches anything that needs 3.11+.
  - `make test-matrix` runs the unit tests on 3.10–3.13.

## 1. Architecture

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
- Identifiers (table and column names) are validated and backtick-quoted by `_sql.quote_identifier`. Values are **always** bound as server-side parameters and never interpolated into SQL.

## 2. Ingest + schema inference

### Type lattice (per column, merged across rows)

| Python value              | Inferred ClickHouse type        |
|---------------------------|---------------------------------|
| `bool`                    | `Bool` (checked before `int`, since `bool` subclasses `int`) |
| `int`                     | `Int64`; `UInt64` if > Int64 max; error beyond UInt64 |
| `float`                   | `Float64`                       |
| `decimal.Decimal`         | `Decimal(38, s)` with `s` = max observed scale (TBD: or Float64 + warning) |
| `str`                     | `String`                        |
| `datetime` (aware/naive)  | `DateTime64(6, 'UTC')`. Naive values are assumed UTC, with a **warning** |
| `date`                    | `Date32`                        |
| `uuid.UUID`               | `UUID`                          |
| `list[float \| int]`      | `Array(Float32)` if every row has the same length >= 2 (embedding); otherwise `Array(Float64)` |
| `list[other]`             | `Array(<inferred elem>)`        |
| `dict`                    | `String` holding serialized JSON, with a **warning**. The JSON type is a deliberate omission |
| `None` / missing key      | marks the column `Nullable(...)` |

### Merge rules when rows disagree

- `Bool + Int` -> `Int64`, **warning** (True/False become 1/0).
- `Int + Float` -> `Float64`. **Warning** if any int is > 2**53, because precision is lost.
- `Date + DateTime` -> `DateTime64`, **info**.
- Anything else, or a mix with `str`, -> `String`, **warning**. The `str()` repr is stored.
- Mixing an `Array` with a scalar raises a **conflict** error. There's no sane widening.
- All-`None` column -> `Nullable(String)`, **warning**.
- `Array` columns can't be `Nullable` in ClickHouse. A missing or None value becomes `[]`, with a **warning**.

`on_conflict="widen"` (default) applies the rules above. `on_conflict="error"` raises `SchemaInferenceError` on the first warning-level widening. That's for callers who'd rather fail than guess.

### Strings are not parsed

`"2024-01-01"` stays a `String`. Guessing dates, numbers, or booleans from strings is the main source of silent corruption in schema inference. We don't do it, and the README explains why. A possible next step is opt-in `parse_strings=True`.

### Existing tables

If the table already exists, we **don't infer**. We read the schema from `system.columns` and validate the records against it.
- A key in a record that has no matching column -> `SchemaMismatchError` (default) or dropped with a warning (`extra_columns="ignore"`).
- A column missing from a record -> NULL if the column is Nullable or has a default; otherwise a row error.
- No `ALTER TABLE` schema evolution. That's a deliberate omission.

### Validation and failure handling

- Each record is validated and coerced against the final schema *before* anything is sent.
- `on_invalid="raise"` (default): reject the whole batch with `RecordValidationError(errors=[RowError(...)])`, listing all bad rows, not just the first.
- `on_invalid="skip"`: write the valid rows and report the rejects in `IngestReport.rejected`.
- Inserts are chunked (`batch_size`, default 10k). **Atomicity across chunks is not guaranteed**. This goes in the docs, and the report says how many rows landed.

### `IngestReport` (what the caller learns)

`table`, `created_table`, `rows_received`, `rows_written`, `schema` (column -> CH type),
`decisions: tuple[InferenceDecision]` (column, chosen type, observed python types, reason, severity),
`rejected: tuple[RowError]`, plus `.warnings` and `.summary()` for logging or feeding to an LLM.

### DDL

`CREATE TABLE IF NOT EXISTS ... ENGINE = MergeTree ORDER BY <order_by or tuple()>`. `order_by` is a parameter. An empty batch raises `SchemaInferenceError`, because there's nothing to infer from.

### Phase 3 notes (deviations / clarifications from §2)

- Order of operations on a new table: infer -> check `order_by` -> validate -> (raise?) -> `CREATE TABLE` -> insert, so nothing is created for a rejected batch. `order_by` rejects Nullable **and Array** columns (arrays are legal sort keys but almost always a mistake, e.g. an embedding), plus unknown/duplicate names.
- No `order_by` adds an INFO decision (column `"order_by"`); `order_by` on an existing table adds an INFO "ignored" decision.
- Existing table, absent-from-every-record columns: omitted from the INSERT only if the server can fill them (DEFAULT/Nullable/Array) or the type is unparsed; a required column with no default is kept in the schema so each row gets a "missing required value" `RowError` (otherwise ClickHouse would silently store `0`/`''`). One INFO decision lists the omitted columns. If no table column appears in any record -> `SchemaMismatchError`.
- `extra_columns="error"` raises even with `on_invalid="skip"` (it is a schema problem, not a row problem). `records` may be any iterable (materialised once); a single mapping raises `TypeError`.
- New error `IngestError(ChaiError)` (`table`, `rows_written`, original as `__cause__`) for a failed insert chunk; any exception from `Transport.insert` is wrapped. DDL failures stay a plain `QueryError`.
- `Transport.insert` is unchanged: `clickhouse-connect` already splits and backtick-quotes `db.table`, so we pass the user's table string and quote it ourselves only in DDL.
- `drop_table` logic lives in `ingest.drop_table(transport, ...)`; `Client.drop_table` just delegates.

### Phase 2 notes (deviations / clarifications from §2)

- Ints beyond UInt64 (or a column mixing negatives with > Int64 max) become `String` + WARNING instead of the "error" in the lattice table. This follows the "lossless beats convenient" rule, and `on_conflict="error"` still fails on it.
- Inference gathers per-column statistics and resolves them once, so merge results don't depend on record order. A decision is reported once per (column, reason), and `chosen_type` is the column's final rendered type.
- `Kind`/`ColumnType` were extended (Int8..UInt64, FixedString, Date, DateTime, plus `precision`/`tz`/`length`) so existing-table columns can be validated with exact ranges. `parse_clickhouse_type` returns `None` for anything else, which means unvalidated pass-through.
- Validation also range-checks Date, Date32, DateTime, DateTime64 and Float32, and rejects Decimal values that would lose fractional digits or overflow the precision.

## 3. Query: the output contract

`client.query(sql, params=None, *, max_rows=500, max_tokens=None, readonly=True, vector_mode="elide") -> QueryResult`

- **Rows are a JSON-safe `list[dict]`.** Values are only `None | bool | int | float | str | list | dict`.
  - `Decimal` -> `str` to keep precision. Callers who want floats can cast in SQL.
  - Int64/UInt64/Int128... outside +/-2**53 -> `str`, because JSON consumers (JS, many LLM tool layers) lose precision. The column metadata says so.
  - `datetime` -> ISO-8601 string with offset. `date` -> `YYYY-MM-DD`.
  - `UUID`, `IPv4/6`, `Enum` -> `str`. `bytes` -> UTF-8 if decodable, otherwise base64 with a note.
  - `NaN` / `inf` -> `None`, with a note. They aren't valid JSON.
  - `Map` -> `dict`, `Tuple` -> `list`, `Nullable` -> `None`.
- **Vectors.** A float array with length > 32 is replaced by `"<vector dim=1536>"` (`vector_mode="elide"`) unless `"full"` is set. Embeddings are pure token waste for an LLM.
- **Size limits.**
  - The server side enforces the limit with the `max_result_rows=max_rows+1` and `result_overflow_mode='break'` settings, plus `max_block_size=max(max_rows+1, 8192)` (`break` is block-granular, see Phase 6 notes). Fetching N+1 tells us whether the result was truncated.
  - `max_tokens` is an optional second budget. Rows are serialized and added while the estimated token count stays under budget. The estimator is `len(json)/4` by default and pluggable through `token_counter=`. We're honest that it's a heuristic.
  - `QueryResult.truncated`, `truncation_reason`, and `row_count` are always populated, so a model never mistakes a partial result for a complete one.
- **Safety.** `readonly=True` sends `readonly=2`. An LLM agent can't `DROP` anything through `query()` unless the caller opts out explicitly.
- **Renderers.** `.to_records()`, `.to_json()`, `.to_markdown()` (compact tables suit LLM context), and `.to_llm_context()` (markdown plus a header line covering row count, truncation, and notes).
- **Errors.** `QueryError` carries the ClickHouse code, the message, and the SQL. The message is short enough to hand back to an agent so it can self-correct.

- **Implementation deviations / clarifications (phase 4).**
  - `query()` also takes `max_cell_chars: int | None = 2000` (per 6b); `None` disables, `< 1` raises `ValueError`. Only top-level string cells are cut.
  - `readonly=True` sends `readonly=2` (not 1): 1 would forbid the `max_result_rows`/`result_overflow_mode` setting changes. `readonly=False` omits the setting.
  - `result_overflow_mode='break'` is block-granular, so the server can return more than `max_rows+1` rows; `coerce_result` always slices client-side and detects truncation by `len(rows) > max_rows`.
  - Big `Int64`/`UInt64` are stringified for the *whole column* (never mixed int/str); `Int128+` always strings. Vector elision is decided by column type (`Array(Float32|Float64|BFloat16)`, > 32 elements), per cell; a column with any elided cell has `json_type="string"`.
  - `Float32` is rounded to 7 significant digits; naive datetimes get no offset plus a note.
  - Notes are collected per column, tagged with the causing row, and dropped if that row was cut. Duplicate column names are renamed (`a`, `a_2`) with a note because rows are dicts.
  - `QueryError` messages are reduced to `Code: N. DB::Exception: ... (NAME)` (HTTP wrapper, version, URL, stack trace dropped); `code` falls back to parsing `Code: N` from the text.
  - `coerce_result(raw, *, max_rows, max_tokens, token_counter, vector_mode, max_cell_chars)` is the reusable pure core (search uses it for JSON-safe hits).

Tradeoffs to document: we don't stream (a pipeline that wants 50k rows should use the driver or `iter_query` next). Strings aren't truncated per cell (TBD: maybe `max_cell_chars`). Stringified big ints are less convenient but always correct.

## 4. Search

`client.search(table, vector, *, k=10, embedding_column="embedding", columns=None, filters=None) -> SearchResult`

- SQL: `SELECT <cols>, cosineDistance(<emb>, {q:Array(Float32)}) AS _distance FROM <t> [WHERE ...] ORDER BY _distance ASC LIMIT {k:UInt32}`. Then `score = 1 - distance`.
- **Validation before the query.**
  - Empty vector, NaN/inf, or a zero vector -> `SearchError`. Cosine is undefined for these.
  - `k < 1` -> `ValueError`.
  - The column must exist and must be `Array(Float32|Float64)`.
  - Dimension mismatch is checked against `length(emb)` of a sample row -> `DimensionMismatchError`.
- Rows with a mismatched-length or zero-norm embedding are excluded in SQL (`length(emb) = {dim}`). ClickHouse would otherwise throw on the whole query. The count of excluded rows isn't reported in v1.
- `filters`: a dict of equality filters (`{"category": "docs"}`), bound as parameters. There's no raw `where=` string, to avoid an injection footgun. A richer filter DSL is a next step.
- Hits reuse the query coercion path, so they're JSON-safe and vectors are elided.
- **Implementation deviations (v1).**
  - `search(..., vector_mode="elide")` was added and mirrors `query`. `SearchResult` has a `notes` field (coercion notes, empty-table remark, dropped non-finite rows).
  - The alias is `__chai_distance` (not `_distance`) to avoid clashing with user columns. The query vector is bound with the column's element type (BFloat16 -> Float32), and a Float32 column rejects values outside the Float32 range.
  - `k` is capped at 10,000. A filter value of `None` means `isNull`, a list/tuple/set means `has(...)`; an empty list or a `None` inside a list is a `SearchError`. Filtering on the embedding column is rejected.
  - Scores are clamped to [-1, 1]; hits with a non-finite distance are dropped with a note. An empty table (no non-empty embedding) returns an empty result, not an error.
- **Limitation: brute-force scan.** It's exact and fine to ~millions of rows. The next step is ClickHouse's `vector_similarity` (HNSW) skip index, which is approximate and version-dependent.

## 5. Test matrix (target)

Unit (FakeTransport, no Docker):
- inference: each lattice row; bool-vs-int ordering; int + float widening; > 2**53 warning; str + int -> String; all-None; missing keys -> Nullable; array + scalar conflict; ragged arrays; embedding detection; nested dicts; naive datetime warning; empty batch; `on_conflict="error"`.
- validation: existing-table extra/missing columns; `on_invalid` raise vs skip; error lists all rows.
- query coercion: every type in section 3; NaN; big ints; vector eliding; truncation via N+1; token budget; renderers; readonly setting sent.
- search: SQL shape and bound params; zero/empty/NaN vectors; dim mismatch; k validation; filters bound as params; score = 1 - distance.
- sql: identifier validation (injection attempts, reserved chars, empty).

Integration (`-m integration`, Docker):
- ingest round trip with a mixed-type batch, then `DESCRIBE` matches the report's schema.
- ingest into an existing table + mismatch.
- query truncation on a 50k-row `numbers()` table really stops at the server. **Corrected in phase 6:** it does not stop early. `break` is block-granular and a 50k result fits in one 65,409-row block, so the server returned all 50,000 rows for `max_rows=100`; `numbers(1000000)` returned 65,409. The test pins this measured behaviour and the SDK's client-side slice makes the contract hold.
- readonly blocks `DROP`.
- search returns the known nearest neighbor; dimension mismatch.

## 6. Phases

1. [x] Scaffold: package layout, pyproject (uv), docker compose, transport, errors, models, test harness, Makefile.
2. [x] Schema inference + validation (pure Python, heaviest unit testing).
3. [x] Ingest orchestration (DDL, existing table path, chunked insert, report).
4. [x] Query contract (coercion, truncation, budget, renderers).
5. [x] Search.
6. [x] Integration tests + `examples/end_to_end.py`.
7. [ ] README write-up + AI workflow notes; final consistency pass (fresh clone -> follow README verbatim).

## 6b. Coordinator decisions (binding for implementers)

- **Decimal:** use `Decimal(38, s)`, where `s` is the max observed scale. If integer digits + scale > 38 -> `String` with a WARNING. Lossless beats convenient.
- **`max_cell_chars`:** `query(..., max_cell_chars: int | None = 2000)`.
  - Longer string cells are cut and get the suffix `"…[+N chars]"`, plus a note. `None` disables it.
  - Without this, a single large text cell could blow the token budget.
- **Token budget smaller than the first row:** return 0 rows, `truncated=True`, `truncation_reason="max_tokens"`, and a note saying the budget is too small for even one row.
- **Drop table:** add a public `Client.drop_table(table, *, if_exists=True)`. The example uses it instead of `_transport`.
- **Missing columns when inserting into an existing table:**
  - Insertable table columns that appear in **no** record are left out of the INSERT, so the table DEFAULT applies.
  - A column present in some records but missing from others -> NULL if Nullable, `[]` for Array, otherwise a `RowError`.
  - MATERIALIZED/ALIAS columns are never inserted. A record that supplies one is a `RowError`.
- **Existing-table validation is strict.** No string parsing ("1" does not go into Int64). The safe widenings are accepted: bool->int, int->float, date->datetime.
- **Types outside our parser** (e.g. `Map`, `IPv4`, `Enum8`) in an existing table: values pass through unvalidated, with an INFO decision noting that the server will validate them.
- **Introspection:** use `chai._introspect.describe_table()`, which already exists. Don't write another `system.columns` query.

### Phase 6 notes (found by running against ClickHouse 25.8)

- **`break` is block-granular** (see §5 above): 50,000 rows returned for `max_rows=100` on `numbers(50000)`, 65,409 on `numbers(1000000)`. README corrected. Coordinator follow-up: also cap `max_block_size` (floor 8192, measured ~1.2x aggregation cost vs ~10x at 101), so a 50k result now ships 8,192 rows.
- **Empty results have no column names** from clickhouse-connect. `query()` now runs `DESCRIBE TABLE (<sql>)` for an empty, column-less result (failures ignored, so DDL/`SHOW` are unaffected); `search` treats a column-less empty main result as "no hits" (it used to raise "distance column missing" when a filter matched nothing).
- **DDL through `query(readonly=False)`** returned the driver's execution summary as a fake one-row result. The transport now routes statements the driver classifies as commands through `command()` and returns an empty result.
- **Non-UTF-8 `String` values** were silently hex-encoded by the driver. The transport asks for bytes and decodes valid UTF-8 itself, so the existing base64 + note path applies.
- **Error text:** the 2 kB "Expected one of: ..." grammar dump and the driver's appended `FORMAT Native` are stripped from `QueryError` messages (short expectation lists are kept).
- **UTC-declared datetime columns** come back naive from the driver; the type says UTC, so cells now carry `+00:00` and no "naive" note. Naive datetimes sent into an *existing* DateTime column get a WARNING decision (they are interpreted as UTC).
- **BFloat16:** `Array(BFloat16)` works end to end on 25.8 (insert via passthrough, `cosineDistance` with a Float32 query vector); no special error path was needed.
- Float32/BFloat16 distances are rounded to 7 significant digits before `score = 1 - d`, like `query()` does for Float32 cells.
- `tests/unit` and `tests/integration` are packages now (`__init__.py`): both have `test_ingest.py`, `test_query.py` and `test_search.py`.

## 7. Open questions / decide while implementing

- `Decimal`: `Decimal(38, s)` vs `Float64` + warning. Leaning towards Decimal, since it's lossless.
- Should `ingest` return a non-raising report for type *conflicts* in `widen` mode, or also log them via `logging`? Plan: both. The library logger is `chai`, with no handlers attached.
- Async client: out of scope. It goes in the README under "next".
- `examples/end_to_end.py` uses `ch._transport.command("DROP TABLE ...")`. That's private access in user-facing code. Options:
  - Add a small public `Client.drop_table(table, if_exists=True)`.
  - Or make `ingest(..., mode="replace")` handle it.
  - Decide in phase 3 and fix the example in phase 6.
  - **Decided (phase 3): `Client.drop_table(table, *, if_exists=True)`.** No `mode="replace"` (destructive flag on the hot path). The example must switch to it in phase 6.
