# Spec: ingest

> **Living spec**: describes how the SDK behaves *now*. Each change edits it in place, and the spec gate reviews that diff. History lives in `docs/intents/`, `docs/plans/` and git.
> Last changed by: [`004-logging`](../plans/004-logging.md) (logging; proposed). Before that, [`003-v1-review-fixes`](../plans/003-v1-review-fixes.md) (R1–R5, N4). Before that, [`001-sdk-v1`](../plans/001-sdk-v1.md): its v1 content was reconstructed after the fact from `docs/PLAN.md` (baseline commit `382eeea`). Statements were consolidated and corrected to match the code as built; the original wording is recoverable with `git show 382eeea:docs/PLAN.md`.
> Covers: `Client.ingest`, schema inference, validation, `drop_table`.

## Type lattice (per column, merged across rows)

| Python value              | Inferred ClickHouse type        |
|---------------------------|---------------------------------|
| `bool`                    | `Bool` (checked before `int`, since `bool` subclasses `int`) |
| `int`                     | `Int64`; `UInt64` if > Int64 max; `String` + WARNING beyond UInt64 (as built) |
| `float`                   | `Float64`                       |
| `decimal.Decimal`         | `Decimal(38, s)`, `s` = max observed scale; `String` + WARNING if integer digits + scale > 38 |
| `str`                     | `String`                        |
| `datetime` (aware/naive)  | `DateTime64(6, 'UTC')`. Naive values are assumed UTC, with a **warning** |
| `date`                    | `Date32`                        |
| `uuid.UUID`               | `UUID`                          |
| `list[float \| int]`      | Embedding (at least one float, every row the same length >= 2): `Array(Float32)`. INFO if every value is exact in Float32; **warning** if narrowing rounds any value (pass Float32-native values, or create the table with `Array(Float64)`, to avoid it); `Array(Float64)` + INFO if any value is outside the Float32 range. Not an embedding: `Array(Float64)`. Int-only lists -> `Array(Int64)` |
| `list[other]`             | `Array(<inferred elem>)`        |
| `dict`                    | `String` holding serialized JSON, with a **warning**. The JSON type is a deliberate omission |
| `None` / missing key      | marks the column `Nullable(...)` |

## Merge rules when rows disagree

- `Bool + Int` -> `Int64`, **warning** (True/False become 1/0).
- `Int + Float` -> `Float64`. **Warning** if any int is > 2**53, because precision is lost.
- `Date + DateTime` -> `DateTime64`, **info**.
- Anything else, or a mix with `str`, -> `String`, **warning**. Values are stored in a canonical text form: `str` as is; `bool`, `dict`, `list` and `tuple` as JSON (`true`/`false`, `{"a": 1}`); `date`/`datetime` as ISO-8601; other scalars via `str()`.
- Mixing an `Array` with a scalar raises a **conflict** error. There's no sane widening.
- All-`None` column -> `Nullable(String)`, **warning**.
- `Array` columns can't be `Nullable` in ClickHouse. A missing or None value becomes `[]`, with a **warning**.

`on_conflict="widen"` (default) applies the rules above. `on_conflict="error"` raises `SchemaInferenceError` on the first warning-level widening.

## Strings are not parsed

`"2024-01-01"` stays a `String`. Guessing dates, numbers, or booleans from strings is the main source of silent corruption in schema inference. A possible next step is opt-in `parse_strings=True`.

## Existing tables

If the table already exists, we **don't infer**. We read its schema with `describe_table()` and validate the records against it.

- A key in a record with no matching column -> `SchemaMismatchError` (default) or dropped with a warning (`extra_columns="ignore"`).
- Insertable columns that appear in **no** record are left out of the INSERT only if the server can fill them (DEFAULT, Nullable, Array) or their type is unparsed (pass-through); one INFO decision lists them. A pass-through column is always left to the server here, because its empty value is the server's to define (geo arrays, aggregate states, `0.0.0.0` for `IPv4`). A required column with no default stays in the schema, so each row gets a "missing required value" `RowError` (see "As built: orchestration").
- A column present in some records but missing from others -> NULL if Nullable, `[]` for Array, otherwise a `RowError`.
- MATERIALIZED/ALIAS columns are never inserted. A record that supplies one is a `RowError`.
- Validation is strict: no string parsing. The safe widenings are accepted: bool->int, int->float, date->datetime.
- `String` columns (including `Nullable(String)` and `Array(String)` elements) accept non-string values in the same canonical text form as above, with one **warning** per column naming the Python types seen. Typed columns never accept text.
- Strings in validated types (`String`, `FixedString`, arrays of them) must be encodable as UTF-8: a lone surrogate (e.g. `"\ud800"`) is a `RowError`, not an insert failure. Strings inside pass-through types (`Map(String, String)`, `Tuple(String)`) aren't checked.
- numpy-style scalars (anything with `.tolist()`, e.g. `numpy.float32`) are converted to Python values before validation, as inference already does. numpy is never imported.
- Types outside our parser (e.g. `Map`, `IPv4`, `Enum8`; `parse_clickhouse_type` returns `None`) pass through unvalidated, with an INFO decision saying the server will validate them. When a value is missing from only *some* records, or is `None`, what it means is read from the outer type string (`types.passthrough_shape`; `LowCardinality` unwrapped, `SimpleAggregateFunction(f, T)` follows `T`). All measured on 25.8:
  - NULL for `Nullable(...)` and `Variant(...)`;
  - `[]` for `Array(...)` and the geo aliases (`Ring`, `LineString`, `Polygon`, `MultiLineString`, `MultiPolygon`; `system.columns` reports the alias, not the array);
  - `{}` for `Map(...)` and `JSON` (the driver stores a `None` in `JSON` as `{}` anyway);
  - `Dynamic`: a `RowError` unless the column is absent from **every** record. clickhouse-connect stores a `None` in `Dynamic` as the string `'NULL'` (measured), while an omitted column gets a real NULL;
  - anything else (`IPv4`, `Int128`, `Enum8`, `Tuple`, `Point`, `AggregateFunction`, …): a `RowError`. The driver would fail the chunk, or store `IPv4` `None` as `0.0.0.0`.
- No `ALTER TABLE` schema evolution. That's a deliberate omission.

## Validation and failure handling

- Each record is validated and coerced against the final schema *before* anything is sent.
- `on_invalid="raise"` (default): reject the whole batch with `RecordValidationError(errors=[RowError(...)])`, listing all bad rows.
- `on_invalid="skip"`: write the valid rows and report the rejects in `IngestReport.rejected`.
- Inserts are chunked (`batch_size`, default 10k). **Atomicity across chunks is not guaranteed.** A failed chunk raises `IngestError(table, rows_written)` with the original exception as `__cause__`. Any exception from `Transport.insert` is wrapped this way; DDL failures stay a plain `QueryError`.

## `IngestReport` (what the caller learns)

- **Fields:**
  - `table`, `created_table`, `rows_received`, `rows_written`
  - `schema` (column -> CH type)
  - `decisions: tuple[InferenceDecision]` (column, chosen type, observed python types, reason, severity)
  - `rejected: tuple[RowError]`
- **Helpers:** `.warnings` and `.summary()`. WARNING decisions are also logged through the `chai.ingest` logger, which has no handlers attached.
- **Logging** (architecture spec, "Logging"): INFO for `CREATE TABLE` / `DROP TABLE` issued and for "wrote N of M rows (K rejected)"; WARNING per lossy decision; DEBUG per insert chunk, with the table, column names, row count and `query_id`, never the rows.

## DDL

`CREATE TABLE IF NOT EXISTS ... ENGINE = MergeTree ORDER BY <order_by or tuple()>`. An empty batch for a new table raises `SchemaInferenceError`. `Client.drop_table(table, *, if_exists=True)` is the public way to drop. There's no `mode="replace"` flag, because a destructive flag doesn't belong on the hot path. The logic lives in `ingest.drop_table`; `Client.drop_table` delegates.

`Transport.insert` receives the caller's table string unchanged: the driver splits and backtick-quotes `db.table` itself. We quote identifiers ourselves only in DDL.

## As built: inference and validation (phase 2)

- Inference gathers per-column statistics and resolves them once, so results don't depend on record order. Each decision is reported once per (column, reason), and its `chosen_type` is the column's final rendered type.
- `Kind`/`ColumnType` were extended (Int8..UInt64, FixedString, Date, DateTime, plus `precision`/`tz`/`length`) so existing-table columns can be validated with exact ranges.
- Validation range-checks Date/Date32/DateTime/DateTime64/Float32. It rejects Decimal values that would lose fractional digits or overflow the precision.
- Naive datetimes sent into an *existing* DateTime column get a WARNING decision, because they're interpreted as UTC.

## As built: orchestration (phase 3)

- **Order of operations on a new table:** infer -> check `order_by` -> validate -> (raise?) -> `CREATE TABLE` -> insert. Nothing is created for a rejected batch.
- **`order_by` checks:** it rejects Nullable **and Array** columns, plus unknown or duplicate names. No `order_by` adds an INFO decision; `order_by` on an existing table adds an INFO "ignored".
- **Required columns:** a required column with no default that's absent from every record gets a "missing required value" `RowError`. Otherwise ClickHouse would silently store `0`/`''`. If no table column appears in any record -> `SchemaMismatchError`.
- **Extra columns:** `extra_columns="error"` raises even with `on_invalid="skip"`, because it's a schema problem, not a row problem.
- **Input shape:** `records` may be any iterable; a single mapping raises `TypeError`.
