# Spec: query

> **Living spec**: describes how the SDK behaves *now*. Each change edits it in place, and the spec gate reviews that diff. History lives in `docs/intents/`, `docs/plans/` and git.
> Last changed by: [`004-logging`](../plans/004-logging.md) (logging, `stats.query_id`; proposed). Before that, [`003-v1-review-fixes`](../plans/003-v1-review-fixes.md) (R6, N5). Before that, [`001-sdk-v1`](../plans/001-sdk-v1.md): its v1 content was reconstructed after the fact from `docs/PLAN.md` (baseline commit `382eeea`). Statements were consolidated and corrected to match the code as built; the original wording is recoverable with `git show 382eeea:docs/PLAN.md`.
> Covers: `Client.query`, the output contract.

`client.query(sql, params=None, *, max_rows=500, max_tokens=None, token_counter=..., readonly=True, vector_mode="elide", max_cell_chars=2000) -> QueryResult`

- **Rows are a JSON-safe `list[dict]`.** Values are only `None | bool | int | float | str | list | dict`.
  - `Decimal` -> `str` to keep precision. Callers who want a number can cast in SQL.
  - Big `Int64`/`UInt64` (outside +/-(2**53-1)) are stringified for the *whole column*, never mixed int/str, and `ColumnMeta.json_type` says `"string"`. `Int128+` is always a string.
  - `datetime` -> ISO-8601, with offset when aware. UTC-declared columns carry `+00:00`. Naive values get a note. `date` -> `YYYY-MM-DD`.
  - `UUID`, `IPv4/6`, `Enum` -> `str`. `bytes` -> UTF-8 if decodable, otherwise base64 with a note.
  - `NaN` / `inf` -> `None`, with a note.
  - `Map` -> `dict`, `Tuple` -> `list`, `Nullable` -> `None`.
  - `Float32` is rounded to 7 significant digits.
- **Vectors.** Elision is decided by column type: `Array(Float32|Float64|BFloat16)` cells longer than 32 elements become `"<vector dim=N>"` unless `vector_mode="full"`. A column with any elided cell has `json_type="string"`.
- **Cells.** Strings longer than `max_cell_chars` are cut with `"…[+N chars]"` plus a note. `None` disables this. Only top-level string cells are cut.
- **Size limits.**
  - We send `max_result_rows=max_rows+1` and `result_overflow_mode='break'`. Fetching N+1 tells us the result was truncated.
  - `break` is block-granular, so we also send `max_block_size=max(max_rows+1, 8192)`, capped at 65,409 (measured; see the Proof section of [`001-sdk-v1`](../plans/001-sdk-v1.md)). We always slice client-side.
  - `max_tokens` is an optional second budget. The default estimator is `len(json)/4`, pluggable through `token_counter=`. If even the first row doesn't fit, we return 0 rows, `truncated=True`, and a note.
  - `truncated`, `truncation_reason`, and `row_count` are always populated.
  - **Limitation: caller SQL can override these limits.** A `SETTINGS max_result_rows=0, max_block_size=…` clause in the statement takes precedence over the settings we send, so the transfer is no longer bounded. `readonly=2` still holds (no writes, no DDL), and the client-side slice still bounds what the caller gets back, but not what crosses the wire. We don't reject `SETTINGS`: that would mean parsing SQL. The real fix is server-side: a settings profile with constraints for the user an LLM queries as (README, "What I'd build next").
- **Arguments.** Validated before any I/O: an empty `sql`, an unknown `vector_mode`, or a `max_rows` / `max_tokens` / `max_cell_chars` that isn't an integer >= 1 raise `ValueError`. Anything with `__index__` counts as an integer (e.g. `numpy.int64`), `bool` is rejected, and `None` is allowed for the last two.
- **Safety.** `readonly=True` sends `readonly=2`, not 1, because 1 would forbid the limit settings above; `readonly=False` omits the setting. DDL run with `readonly=False` goes through the driver's `command()` path.
- **Empty results** carry their columns: the driver returns none, so we run `DESCRIBE TABLE (<sql>)` and ignore any failure.
- **Notes** are collected per column, tagged with the row that caused them, and dropped if that row was cut. Duplicate column names are renamed (`a`, `a_2`) with a note.
- **Renderers.** `.to_records()`, `.to_json()`, `.to_markdown()`, `.to_llm_context()`.
- **Errors.** `QueryError` carries the code, the SQL, and a message reduced to `Code: N. DB::Exception: ... (NAME)`. We strip the HTTP wrapper, version, URL, stack trace, the 2 kB "Expected one of" grammar dump, and the driver's `FORMAT Native`. When the exception has no integer `code`, it's parsed from `Code: N` in the text.
- **Reuse.** `coerce_result(...)` is the pure core; search reuses it.
- **`stats`** holds `read_rows`, `read_bytes`, `elapsed_ms` and `query_id`, the id of the statement in `system.query_log`. A result rebuilt from `DESCRIBE` keeps the original statement's id.
- **Logging** (architecture spec, "Logging"): `chai.transport` DEBUG lines for each statement (SQL text, parameter names, settings, `query_id`, elapsed, rows); `chai.query` DEBUG for rows returned and `truncated` with its reason. Never parameter values or cell data.
- **Deliberately omitted:** streaming or pagination, SQL rewriting, and a real tokenizer dependency.
