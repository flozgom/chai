# chai: ClickHouse for AI data applications

[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-3776AB?logo=python&logoColor=white)](.python-version)
[![ClickHouse](https://img.shields.io/badge/ClickHouse-25.8%20LTS-FFCC01?logo=clickhouse&logoColor=black)](docker-compose.yml)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![mypy: strict](https://img.shields.io/badge/mypy-strict-2A6DB2)](https://mypy-lang.org/)
[![Typed: PEP 561](https://img.shields.io/badge/typing-PEP%20561-blue)](src/chai/py.typed)
[![Runtime deps: 1](https://img.shields.io/badge/runtime%20deps-1-brightgreen)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

A lightweight Python SDK for using ClickHouse in AI applications. It has three operations:

- **`ingest`**: writes a list of dicts to a table. It infers and validates the schema and reports the inference decisions it made.
- **`query`**: runs SQL and returns bounded, JSON-safe results shaped for LLMs and pipelines.
- **`search`**: returns the top-k rows by cosine similarity over an embedding column.

> Built with an AI-native workflow: every change goes from an [intent](docs/intents/) to the living [specs](docs/specs/) to a [plan](docs/plans/), and is checked against [`REVIEW.md`](REVIEW.md). Details are under "AI workflow" below.

## Quickstart

Requirements: [uv](https://docs.astral.sh/uv/) and Docker (for the bundled ClickHouse).
uv provides Python itself. The project pins 3.10 in `.python-version`, the minimum supported
version, so 3.11+-only features can't slip in unnoticed.

```bash
docker compose up -d --wait        # ClickHouse 25.8 on localhost:8123 (user/pass/db: chai)
uv sync                            # creates .venv from uv.lock (package + dev group)
uv run pytest                      # unit tests always run; integration tests run if ClickHouse is up
uv run python examples/quickstart.py   # the snippet below, as-is
uv run python examples/end_to_end.py   # longer tour: warnings, truncation, filters
```

`make` provides short aliases for the same commands: `make check` (lint, types, tests),
`make test-matrix` (unit tests on Python 3.10–3.13), `make quickstart`, `make example`, and `make build`.

CI (`.github/workflows/ci.yml`) runs these same `make` targets on every push, plus the integration tests and both examples against ClickHouse 25.8.

To use the SDK from another project: `uv add /path/to/this/repo` (or `pip install /path/to/this/repo`).

Connection settings come from `CLICKHOUSE_HOST`, `CLICKHOUSE_PORT`, `CLICKHOUSE_USER`,
`CLICKHOUSE_PASSWORD`, `CLICKHOUSE_DATABASE`, and `CLICKHOUSE_SECURE` (see `.env.example`;
`CLICKHOUSE_SECURE` accepts `1/true/yes/on` or `0/false/no/off`, and anything else is a `ConfigurationError` rather than a silent fall back to plaintext).
The defaults match `docker-compose.yml`.

**Logging.** The SDK is silent unless your application configures logging. It only adds a
`NullHandler`, never an output handler. To see what it does, turn on the `chai` loggers:
`logging.getLogger("chai").setLevel(logging.DEBUG)`, plus a handler (e.g. `logging.basicConfig()`).
- **What you get:**
  - DEBUG from `chai.transport` for every statement: the SQL, parameter names, settings, `query_id`, elapsed time and rows;
  - DEBUG outcomes from `chai.query` and `chai.search`;
  - INFO from `chai.ingest` when it creates or drops a table and for rows written;
  - WARNING for lossy inference decisions.
- **What you never get:** parameter values, row data, embeddings, credentials, or ClickHouse error text. Error text can echo a value; the full text is still on the exception you catch.
- **Correlation:** `result.stats["query_id"]` finds the statement in `system.query_log`.

```python
from chai import Client

with Client.from_env() as ch:
    report = ch.ingest("docs", records)          # IngestReport
    result = ch.query("SELECT * FROM docs")      # QueryResult
    hits = ch.search("docs", query_vec, k=5)     # SearchResult
```

`records` and `query_vec` come from [`examples/sample_data.py`](examples/sample_data.py). It holds 11 documents with deliberately messy fields (a `rating` column that mixes numbers and text, `author` missing from some records, timezone-aware datetimes) and 64-dimensional embeddings grouped by topic, so ingest has something to report and search results mean something. [`examples/quickstart.py`](examples/quickstart.py) runs the snippet as-is and leaves the `docs` table in place for you to explore.

## Design decisions and tradeoffs

### Ingest

`client.ingest(table, records, *, on_conflict="widen", on_invalid="raise", extra_columns="error", order_by=(), batch_size=10_000)` returns an `IngestReport`. `records` is any iterable of mappings (materialised once). The aim is "just hand it dicts" without silent corruption.

- **Two paths, picked by whether the table exists.** New table: infer a schema from the whole batch (order-independent), validate every record against it, and only then `CREATE TABLE IF NOT EXISTS ... ENGINE = MergeTree ORDER BY <order_by or tuple()>`, so a rejected batch leaves nothing behind. Existing table: we **never infer and never `ALTER`**; the server's `system.columns` is the contract, and rows are sent with the server's own type strings. Schema evolution is deliberately out of scope.
- **Inference is conservative.** Strings are never parsed into dates/numbers, `dict` becomes JSON text, naive datetimes are assumed UTC, an all-null column is `Nullable(String)`, mixed types widen to `String` (bools, dicts and lists as JSON, other values via `str()`). Embeddings (equal-length float lists) become `Array(Float32)`: INFO when every value is exact in Float32 (e.g. numpy `float32` output), a WARNING when narrowing rounds values (pre-create the table with `Array(Float64)` to keep them), and `Array(Float64)` when a value is beyond the Float32 range. numpy arrays and scalars are converted with `.tolist()` everywhere (numpy is never imported). Each of those is an `InferenceDecision` (lossy ones are `WARNING`, also sent to the `chai.ingest` logger; the library never configures handlers). `on_conflict="error"` turns any warning-level decision into `SchemaInferenceError` instead.
- **`order_by` is validated before any DDL.** Unknown, duplicate, `Nullable` (ClickHouse rejects them) or array columns raise `SchemaInferenceError`. Without `order_by` we use `ORDER BY tuple()` and say so in an INFO decision: correct but no primary-index pruning. On an existing table `order_by` is ignored (INFO decision).
- **Bad rows.** `on_invalid="raise"` (default) rejects the whole batch with `RecordValidationError`: the message has the count and the first 3 errors, `.errors` has all of them, and nothing is created or written. `"skip"` writes the valid rows and returns the rest as `report.rejected` (`RowError` with row index, column, message, value repr). With zero valid rows we still create a new table but issue no insert.
- **Existing-table rules.** Keys that aren't columns raise `SchemaMismatchError` (extras sorted, table columns listed) or, with `extra_columns="ignore"`, are dropped with a WARNING per column. A record that supplies a `MATERIALIZED`/`ALIAS` column is a `RowError`. Naive datetimes sent to a `DateTime`/`DateTime64` column are interpreted as UTC, with a WARNING decision. Columns absent from *every* record are left out of the INSERT so the table `DEFAULT`/`NULL`/`[]` applies (INFO decision); a required column of a type we validate, with no default, that is absent everywhere is a row error instead of a silent `0`/`''`. One INSERT has one column list, so a `DEFAULT` column supplied by only *some* records is a row error for the others (the message says so); supply it everywhere or nowhere. Types we can't validate (`Map`, `Enum`, `IPv4`, ...) pass through with an INFO decision "validated by server"; but when a value is missing from only *some* records we still decide it: NULL for `Nullable`/`Variant`, `[]` for `Array` and geo types, `{}` for `Map`/`JSON`, otherwise a `RowError` rather than the driver's `0.0.0.0` or a failed chunk. `Dynamic` must be supplied in every record or in none, because the driver stores a `None` there as the string `'NULL'`. A pass-through column absent from *every* record is left to its table default (INFO decision). Validation is strict: `"1"` never goes into an `Int64`; only bool->int, int->float and date->datetime are accepted. `String` columns are the exception by design: a non-string value is stored in the same text form as on a new table, with a WARNING naming the Python types seen. In the types chai validates (`String`, `FixedString`, and arrays of them), a string that can't be encoded as UTF-8 (a lone surrogate) is a `RowError`, not an insert failure; inside pass-through types such as `Map(String, String)` the server still decides.
- **Chunked, not atomic.** Rows are inserted in `batch_size` chunks (order preserved). If chunk N fails, earlier chunks stay: `IngestError` says how many rows landed (`.rows_written`), that ingest is not atomic across chunks, and keeps the `QueryError` as `__cause__`. There is no rollback or dedup/idempotency key; a retry of a failed batch can duplicate the rows that already landed, so retry only the remainder (or use a `ReplacingMergeTree` yourself).
- **What the caller learns.** `report.rows_received/rows_written`, `created_table`, `schema` (column -> ClickHouse type), `decisions` (every choice we made, with the Python types seen), `warnings`, `rejected`, and `summary()`: a compact multi-line text (`Wrote 998 of 1000 rows to `docs` (table created).`, schema, warnings, up to 5 rejected rows) for logs or an LLM.
- **Small extras.** `client.drop_table(table, *, if_exists=True)` (validated and quoted) so examples and tests don't reach into private transport state. `db.table` names work everywhere.
- **Deliberately omitted.** Schema evolution, upserts/dedup, async inserts, streaming/generator-aware memory use (the batch is materialised once so it can be inferred and validated before any write), parsing strings into richer types, a `JSON` column type (dicts are stored as text with a warning), and a pandas/Arrow fast path. A concurrent writer creating the same table between our existence check and `CREATE ... IF NOT EXISTS` would make us insert with inferred types into its table; the server rejects incompatible rows (surfacing as `IngestError`).

### Query

`client.query(sql, params=None, *, max_rows=500, max_tokens=None, max_cell_chars=2000, readonly=True, vector_mode="elide")` returns a `QueryResult`: a JSON-safe `rows: list[dict]`, per-column metadata, and explicit truncation fields. The caller is usually an LLM or a JSON pipeline, so the output contract matters more than the SQL plumbing.

- **JSON-only values.** Every cell is `None | bool | int | float | str | list | dict`, so `json.dumps(result.rows)` can't fail and nothing driver-specific leaks. `Decimal` becomes a string (keeps precision; cast to `Float64` in SQL if you want a number), `datetime` is ISO-8601 (with offset when aware; a column declared `DateTime64(.., 'UTC')` is returned with `+00:00`, a timezone-less `DateTime` stays naive and gets a note), `UUID`/`IP`/`Enum` are strings, `Map` is a dict with string keys, `Tuple` is a list. `NaN`/`inf` become `null` with a note, since they aren't valid JSON.
- **Big integers are stringified per column, not per value.** If any `Int64`/`UInt64` value in a column is outside +/-(2^53-1), the whole column is returned as strings and `ColumnMeta.json_type` says `"string"`. A column that is sometimes an int and sometimes a string is the worst outcome for a consumer, so we trade convenience for a stable type. `Int128`/`UInt128`/`Int256`/`UInt256` are always strings.
- **Float32 is rounded to 7 significant digits.** The driver widens to a Python float, which turns `0.1` into `0.10000000149011612`: noise that wastes tokens and looks like a bug.
- **Vectors are elided.** A `Array(Float32|Float64|BFloat16)` cell longer than 32 elements becomes `"<vector dim=1536>"` (decided by column type, so a long `Array(Int32)` is left alone). A 1536-dim embedding is roughly 8k tokens that say nothing to a model. `vector_mode="full"` opts out.
- **Bounded by construction.**
  - Rows: we send `max_result_rows = max_rows + 1` with `result_overflow_mode = 'break'`. Seeing `max_rows + 1` rows is how we know the result was cut (`truncated=True`, `truncation_reason="max_rows"`); `row_count` is always the number of rows actually returned, and we always slice client-side.
  - **`break` alone doesn't bound the transfer (measured on ClickHouse 25.8).** The limit is only checked between blocks, and the default block is 65,409 rows, so with `max_rows=100` a 50k-row `SELECT` came back **whole**. We therefore also cap `max_block_size` at `max(max_rows + 1, 8192)`: the same query now ships 8,192 rows. The floor exists because small blocks slow big scans down. Measured: a 10M-row `GROUP BY` went from 20 ms to 228 ms at a block size of 101, while at 8192 a 100M-row `GROUP BY` went from 89 ms to 107 ms (~20%). That ~20% is what we pay on heavy aggregations for an 8x cap on what an LLM caller might be sent.
  - Tokens: `max_tokens` adds rows while the estimated token count of each row's compact JSON stays in budget (`len/4` by default, pluggable via `token_counter=`, e.g. a real tokenizer). It is a heuristic and the docs say so. If even the first row doesn't fit, you get 0 rows, `truncated=True` and a note saying so, rather than a silent empty result.
  - Cells: strings over `max_cell_chars` (default 2000, `None` disables) are cut with a `"…[+N chars]"` suffix and a note, so one giant text value can't blow the budget on its own. Only top-level string cells are cut; nested strings are covered by `max_tokens`.
- **Empty results keep their columns.** The driver returns no column names when a result has no rows, so `query()` asks the server for the statement's shape (`DESCRIBE TABLE (<sql>)`, which does not run it) and `0 rows · columns: ...` stays informative. Statements that can't be described (DDL, `SHOW`) keep an empty result.
- **Binary strings are never mistaken for text.** `String` values that are not valid UTF-8 are returned base64-encoded with a note (the driver alone would silently return a hex string, indistinguishable from text).
- **No silent decisions.** Every coercion that changes a value (NaN to null, base64 for non-UTF-8 bytes, naive datetimes, elided vectors, cut strings, renamed duplicate column names) appears in `result.notes` (deduplicated, deterministic order) and in the affected `ColumnMeta.note`. Notes caused only by rows that were cut are not reported.
- **Read-only by default.** `readonly=True` sends `readonly=2`, not `1`: the server rejects writes and DDL but still allows the per-query setting changes we need for the row limits (`readonly=1` would reject those). Pass `readonly=False` to run DDL/inserts through `query()`.
- **Values go in `params`, never into the SQL string.** Use `{name:Type}` placeholders. We strip trailing whitespace and `;` so a model-written statement ending in `;` doesn't break.
- **Limitation: SQL can override the limits.** A `SETTINGS max_result_rows=0, max_block_size=…` clause inside the statement wins over the settings we send, so the transfer is no longer bounded. `readonly=2` still blocks writes and the client-side slice still bounds what you get back. We don't reject `SETTINGS`, because that means parsing SQL; the fix belongs on the server ("What I'd build next", item 2).
- **Renderers.** `.to_records()`, `.to_json()` (deterministic, includes columns/truncation/notes), `.to_markdown()` (GFM, `|` and newlines escaped), and `.to_llm_context()`: one header line (`500 rows (truncated: max_rows — more rows exist) · columns: id Int64, ...`), note bullets, then the table. Truncation is stated in words so a model can't mistake a partial result for a complete one.
- **Errors.** `QueryError` keeps the ClickHouse `code` and the SQL, and its message is just `Code: 62. DB::Exception: Syntax error ... (SYNTAX_ERROR)`, with the HTTP wrapper, version trailer, URL and stack trace removed, so it can be handed straight back to an agent to fix its SQL. The driver exception is kept as `__cause__`.
- **Deliberately omitted.** No streaming or pagination (a pipeline that wants 50k rows should use the driver or an `iter_query` next step); no SQL parsing or rewriting (no auto-`LIMIT`, no statement allow-list: the server's `readonly` is the guard); no real tokenizer dependency; `Decimal` is never silently turned into a float; `stats` only exposes `read_rows`, `read_bytes`, `elapsed_ms` and `query_id`.

### Search

`client.search(table, vector, *, k=10, embedding_column="embedding", columns=None, filters=None, vector_mode="elide")` returns a `SearchResult`: `hits` (each a `SearchHit` with `score` and a JSON-safe `record`), `dimension`, `metric="cosine"` and `notes`.

- **Exact cosine top-k.** `ORDER BY cosineDistance(...) ASC LIMIT k` over a full scan; `score = 1 - distance` (in [-1, 1], higher is closer, clamped so float noise can't give 1.0000001). Exact results and zero tuning, at the cost of O(rows) per query, which is fine up to roughly millions of rows.
- **Everything checkable is checked before the first query.** `k` must be an int in 1..10,000 (`ValueError`; `True` is rejected). The vector must be a non-empty list/tuple/numpy-like (`.tolist()`) of finite real numbers (no bools, strings, NaN/inf) with a non-zero norm, otherwise `SearchError` says which element is wrong. Cosine is undefined for a zero vector and ClickHouse would return NaN, so we fail loudly instead. The norm is also checked in the column's precision once the column type is known: ClickHouse squares the vector in Float32 for a Float32 column, so `[1e-30, …]` has norm 0 there (every distance `-inf`, no hits) and `[1e20, …]` overflows (every distance `1.0`, an arbitrary ranking). Both raise `SearchError` (measured on 25.8).
- **Introspection gives actionable errors.** Missing table, missing embedding column, or an embedding column that isn't `Array(Float32|Float64|BFloat16)` raise `SearchError` naming the actual type. Unknown `columns` are listed together; an unknown `filters` name is reported on its own (the first one found). A one-row probe (`length(emb)`) compares dimensions and raises `DimensionMismatchError(expected, got)` instead of a ClickHouse array-size error. An empty table, or a filter that matches nothing, returns an empty result (with a note), not an error.
- **Values are always bound.** The query vector, `dim`, `k` and every filter value are `{name:Type}` parameters; only validated identifiers reach the SQL string. The vector is bound with the column's own element type (`Float32`/`Float64`; `BFloat16` columns use `Float32`) so the server doesn't cast between widths. Float32 columns reject values outside the Float32 range rather than letting them overflow.
- **Bad rows are excluded, not fatal.** `WHERE length(emb) = dim AND L2Norm(emb) > 0` skips rows with a wrong-length or zero-norm embedding (e.g. a failed embedding call stored as `[]` or zeros); otherwise one such row would fail the whole query. We don't count or report the excluded rows in v1. Rows whose distance is still non-finite (an embedding containing NaN/inf) are dropped with a note. A stored embedding whose own norm overflows its float type is **not** caught: it scores 0 whatever its direction (measured on 25.8).
- **Filters are equality only.** `{"category": "docs"}` -> `category = {f0:String}`; `None` -> `isNull(category)`; a list/tuple/set -> `has({f1:Array(T)}, category)` ("any of"). `T` is the column's type with `Nullable`/`LowCardinality` stripped. An empty list is a `SearchError` (it would match nothing, almost always a bug) and so is `None` inside a list. There is deliberately no raw `where=` string: it would be an injection footgun in an SDK made to be driven by LLMs.
- **LLM-safe hits.** Records go through the same `coerce_result` as `query()` (JSON-safe values, cut long strings, notes). By default the embedding column isn't selected at all; if you ask for it explicitly it's elided to `"<vector dim=N>"` unless `vector_mode="full"`.
- **Read-only.** Both search queries run with `readonly=2`.
- **Deliberately omitted / failure modes.** No approximate index: ClickHouse's vector similarity (HNSW) index is approximate, needs an explicit index definition and a different query shape, and its availability depends on the server version, so it is the next step rather than a silent behaviour change. Only cosine (no L2/dot). The dimension check samples a single row, so a table with mixed dimensions is judged by that row (other-length rows are still excluded from results). No score threshold, hybrid (keyword + vector) search or pagination beyond `k`. Ties in distance are returned in arbitrary order.

## Known limitations and deliberate omissions

Each operation above ends with its own "Deliberately omitted" list. This section covers review
findings, what cuts across all three operations, and what hasn't been verified.

### Review findings

The first fresh-context review of v1 (the reviewer subagent, using [`REVIEW.md`](REVIEW.md))
found five important bugs and six smaller issues, each reproduced. All of them were closed in
change [`003-v1-review-fixes`](docs/plans/003-v1-review-fixes.md):
- the eight code fixes each started from a test seen to fail before the change;
- R6 is documented as a limitation, because a fix would mean parsing SQL (`SETTINGS`, under Query);
- N2 and N4 were documentation corrections. The findings and their dispositions are in the
[review log](docs/plans/001-sdk-v1.md#review-log).

### Open issues

The last review of change 004 ([review log](docs/plans/004-logging.md#review-log)) found three
small issues. They're deliberately left open, because they're outside the take-home's scope:
- **L13: a non-string table name raises a bare `AttributeError`** (`drop_table(5)`) instead of a
  `ChaiError`. It's a gap in the "only `ChaiError` escapes" rule; string names are validated.
- **L12: extra record keys are logged unescaped.** With `extra_columns="ignore"`, a dropped key
  is logged as-is at WARNING, so an odd key (with a newline, say) can split a log line. It's a
  key, never a value.
- **L14: non-string parameter keys are `str()`-ed in the DEBUG line.** This is off-contract, and
  the driver rejects such keys anyway.

### Cross-cutting omissions

- **Single node only.** DDL creates a plain `MergeTree` table, with no `ON CLUSTER`, `Replicated*` or `Distributed` tables. Fine for one server or ClickHouse Cloud's managed replication; untested on a self-managed cluster.
- **No async client.** The driver ships one, but each operation would need an async twin and its own tests. An agent framework running many tool calls concurrently would want this.
- **No retry policy of our own.**
  - Connection and query timeouts are fixed at 10 s and 60 s in `ClientConfig`, and aren't read from the environment.
  - Retrying is left to the caller on purpose: retrying an ingest isn't idempotent (see Ingest, "Chunked, not atomic").
- **Pure-Python data path.**
  - Inference, validation and coercion go value by value in Python, and the batch is held in memory.
  - That's fine for agent-sized batches (thousands of rows). It isn't a bulk loader: use the driver's Arrow/pandas inserts for millions of rows.
- **Logging, but no metrics or tracing.** There's a logging contract (Quickstart, "Logging"; spec: architecture), and every statement carries a `query_id`. There are no metrics, no OpenTelemetry spans, and callers can't supply their own `query_id` or trace id.
- **No pydantic: the result types are frozen dataclasses.**
  - **What pydantic is for:** checking untrusted input against a schema known ahead of time. `IngestReport`, `QueryResult` and `SearchResult` are outputs the SDK builds from data it has already checked, so validating them again adds nothing.
  - **It doesn't fit record validation in `ingest` either:**
    - The schema is inferred at runtime.
    - Pydantic's default lenient conversion (`"1"` becomes `1`) breaks our rule that strings are never parsed.
    - The ClickHouse-specific checks would be custom validators anyway: `Int8` to `UInt64` ranges, `Decimal(P,S)` limits, and the `DateTime64` and `Date32` date ranges.
    - Its errors would have to be translated into `RowError` and `InferenceDecision`.
  - **Cost:** it would add `pydantic-core`, a compiled package, plus two other packages to an SDK with one runtime dependency. It would also constrain which pydantic version users can install, a common source of conflicts in AI stacks.
  - **What we give up:** pydantic-core's Rust validator would probably check very large batches faster than our pure-Python code.
  - **Next step, without depending on pydantic:**
    - Accept any object with a `model_dump()` method as a record.
    - Publish JSON Schemas of the result types for LLM tool-calling.

### Not verified

The test suite covers Python 3.10–3.13 and a single server version (ClickHouse 25.8, in Docker,
UTC). These haven't been exercised:
- TLS (`CLICKHOUSE_SECURE=true`) and ClickHouse Cloud;
- a server timezone other than UTC;
- very large inserts (memory use);
- concurrent writers to the same table;
- other server versions.

## What I'd build next

In priority order: the gaps a real AI-backend user would hit first.

1. **Approximate vector search.**
   - Opt-in support for ClickHouse's vector similarity (HNSW) index: a helper to create it, plus `search(..., approximate=True)`.
   - ClickHouse 25.8 exposes it behind `allow_experimental_vector_similarity_index`, which is why v1 stays exact by default.
   - Exact search would remain the reference for testing recall.
2. **Server-enforced limits for agent users.** A ClickHouse settings profile with constraints (fixed `readonly`, capped `max_result_rows` and `max_block_size`) for the user an LLM queries as. That closes the `SETTINGS` bypass at the server, where it belongs, without parsing SQL.
3. **Agent integration.** Expose `query` and `search` as tool definitions (JSON Schema plus `to_llm_context()` output) or as an MCP server. Accept pydantic models as records via `model_dump()`, as described under the pydantic item above.
4. **A pipeline path next to the LLM path.**
   - `iter_query()` would stream pages or Arrow batches without the LLM limits.
   - A columnar ingest path would take Arrow, pandas or numpy without per-value Python.
   - The bounded `query()` contract stays as it is.
5. **Idempotent ingest.**
   - Pass a per-chunk `insert_deduplication_token` (available on 25.8) so a retried batch doesn't duplicate rows that already landed.
   - Optional `ReplacingMergeTree` creation for upserts.
6. **Opt-in schema evolution.** `ingest(..., evolve="add_columns")` would `ALTER TABLE ADD COLUMN` for new keys, with every addition reported as an `InferenceDecision`.
7. **Evals of the LLM-facing output.** Check whether a model answers correctly from `to_llm_context()`, especially on truncated results, and tune the defaults (`max_rows`, `max_cell_chars`, the vector elision threshold) from measured results rather than judgment.
8. **Async client and a server-version matrix** (current LTS releases plus ClickHouse Cloud) in CI.

## AI workflow

Built with Claude Code: Claude Opus 5.5 coordinated, and Claude Sonnet 5.5 subagents did most of
the v1 implementation. Every session, including what I accepted, changed and rejected, is logged in
[`docs/AI_WORKFLOW.md`](docs/AI_WORKFLOW.md).

**How the work was organised**
- **Plan before code.** The brief became a written design: type lattice, query output contract,
  search design and test matrix. Open questions were settled as binding decisions *before* any
  delegation, so agents working in parallel couldn't each invent their own answer.
- **Delegation by file ownership.** Five subagents worked in three dependency waves, and no two
  agents ever edited the same file region. The coordinator ran the full suite between waves and
  reviewed every recorded deviation.
- **Gated changes after v1.** Changes after v1 follow these steps. 003 collapsed them into one
  end-of-change review (see Limits); 002 and the final README pass went through `/gate`:
  1. an [intent](docs/intents/);
  2. a diff to the living [specs](docs/specs/);
  3. a [plan](docs/plans/) with a Proof section;
  4. the build;
  5. `/gate`: a fresh-context `verifier` and `reviewer` (against [`REVIEW.md`](REVIEW.md)) in
     parallel, then my accept, then the commit.
- **Enforced, not just asked.** In a Claude Code session started at the repo root, a Stop hook
  blocks a code-changing turn from ending while `make check` fails, up to three times, then
  warns. CI runs the same targets (change [002](docs/plans/002-workflow-controls.md)).
  [`AGENTS.md`](AGENTS.md) holds the commands, the invariants and a list of "things Claude gets
  wrong", seeded from real mistakes.

**What I changed or rejected**
- **The scaffold's packaging.** It started on hatchling and pip. At my request it was switched
  to uv (`uv_build`, a lockfile, and a 3.10 pin).
- **The block-size bound.** The integration agent found that `result_overflow_mode='break'`
  doesn't bound the transfer and proposed documenting it. The coordinator benchmarked block sizes
  and added the `max_block_size` cap instead (Query, above).
- **A pushback from the agent that I accepted.** I suggested a `docs/evals/` folder; the agent
  argued that the playbook's evals test the agent setup, not the SDK, so an empty folder would
  read worse than none.
- **Review findings are triaged in writing.** I triaged the v1 review myself: fix, document or
  dismiss, with a reason. Findings raised during a change are dispositioned by the coordinator,
  and I accept or send back the change with that log in front of me. Every disposition is in the
  plan's review log.

**What the AI got wrong, and what caught it**
- **The fake transport encoded beliefs, not facts.** 9 bugs passed 650 unit tests and failed
  only against real ClickHouse. Since then, anything that depends on driver behaviour gets an
  integration test.
- **The first fresh-context review of v1 found 5 Important bugs and 6 smaller issues.** Two of
  them made README claims false. R1, an Important bug, was fixed from a failing test in
  [003](docs/plans/003-v1-review-fixes.md); N2, a nit, was fixed by correcting the README.
- **Fixes need review too.** The 003 fix for pass-through types introduced a regression that the
  reviewer caught twice. The agent reverted its own design rather than patch a type-name list.
  The workflow tooling in 002 needed three gate runs before the reviewer had no Important
  findings.
- **Measured, not recalled.** Action versions and inputs were read from source, and server and
  driver behaviour was probed on 25.8. The probing turned up three new findings:
  - a query vector whose squared norm overflows makes search ranking arbitrary (fixed);
  - a stored embedding with the same problem always scores 0 (documented);
  - the driver stores a `None` in a `Dynamic` column as the string `'NULL'` (guarded in ingest).

**Limits of the process**
- v1's intent, spec and plan were reconstructed after the build, and are labelled as such.
- For 003 I let the agent collapse the gates into one end-of-change review.
- CI hasn't run on GitHub yet, because there is no remote.
- There are no evals of the LLM-facing output yet (see "What I'd build next").
