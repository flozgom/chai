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

- **`ingest`** writes a list of dicts to a table. It infers and validates the schema, and reports every decision it made.
- **`query`** runs SQL and returns bounded, JSON-safe results shaped for LLMs and pipelines.
- **`search`** returns the top-k rows by cosine similarity over an embedding column.

This README gives the decisions and their tradeoffs. The full behaviour of each operation is in
the living specs: [`ingest`](docs/specs/ingest.md), [`query`](docs/specs/query.md),
[`search`](docs/specs/search.md) and [`architecture`](docs/specs/architecture.md).

## Quickstart

Requirements: [uv](https://docs.astral.sh/uv/) and Docker (for the bundled ClickHouse). uv
provides Python itself. `.python-version` pins 3.10, the minimum supported version, so
3.11+-only features can't slip in unnoticed.

```bash
docker compose up -d --wait            # ClickHouse 25.8 on localhost:8123 (user/pass/db: chai)
uv sync                                # creates .venv from uv.lock (package + dev group)
uv run pytest                          # unit tests always; integration tests if ClickHouse is up
uv run python examples/quickstart.py   # the snippet below, as-is
uv run python examples/end_to_end.py   # longer tour: warnings, truncation, filters
```

```python
from chai import Client

with Client.from_env() as ch:
    report = ch.ingest("docs", records)          # IngestReport
    result = ch.query("SELECT * FROM docs")      # QueryResult
    hits = ch.search("docs", query_vec, k=5)     # SearchResult
```

`records` and `query_vec` come from [`examples/sample_data.py`](examples/sample_data.py): 11
documents with deliberately messy fields (a `rating` column mixing numbers and text, a sometimes
missing `author`, timezone-aware datetimes) and 64-dimensional embeddings grouped by topic.

- **`make` aliases:** `make check` (lint, types, tests), `make test-matrix` (unit tests on
  3.10–3.13), `make quickstart`, `make example`, `make build`.
- **CI:** [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs the same targets on every
  push and pull request, plus the integration tests and both examples against ClickHouse 25.8.
- **Use it from another project:** `uv add /path/to/this/repo` (or `pip install /path/to/this/repo`).
- **Connection:** `CLICKHOUSE_HOST`, `CLICKHOUSE_PORT`, `CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD`,
  `CLICKHOUSE_DATABASE` and `CLICKHOUSE_SECURE` (see [`.env.example`](.env.example)). The defaults match `docker-compose.yml`. A
  `CLICKHOUSE_SECURE` value that isn't `1/true/yes/on` or `0/false/no/off` is a
  `ConfigurationError`, never a silent fall back to plaintext.

## Architecture

```mermaid
flowchart TB
    app["Your app or LLM agent"] --> client["chai.Client"]
    client --> ingest["ingest()<br/>infer → validate → CREATE → chunked INSERT"]
    client --> query["query()<br/>bounded SQL → coerce_result"]
    client --> search["search()<br/>checks → probe → cosine top-k"]
    ingest --> schema["schema/<br/>inference · validation · types"]
    search -- "reuses" --> query
    ingest & query & search --> logging["LoggingTransport<br/>query_id per statement · DEBUG trail"]
    logging --> seam{{"Transport (Protocol)"}}
    seam --> real["ClickHouseConnectTransport<br/>the only clickhouse_connect import"]
    seam -. "unit tests" .-> fake["FakeTransport<br/>tests/conftest.py"]
    real -- "HTTP :8123, values always bound" --> ch[("ClickHouse 25.8")]
```

- **One I/O seam.** Every statement goes through `Transport`. The SDK logic (inference,
  validation, coercion, truncation, SQL building) is unit-tested against `FakeTransport` without
  Docker; an integration suite proves the SQL on a real server.
- **Plain results.** `IngestReport`, `QueryResult` and `SearchResult` are frozen dataclasses with
  JSON values only. No driver type leaks out.
- **One error hierarchy.** Only `ChaiError` subclasses escape, each raised `from` the driver
  exception. `QueryError` keeps the ClickHouse error code.
- **Safe SQL.** Values are always bound as `{name:Type}` parameters. Identifiers are validated and
  backtick-quoted.

**Public API** (`chai.__all__`): `Client`, `ClientConfig`; results `IngestReport`,
`InferenceDecision`, `RowError`, `Severity`, `QueryResult`, `ColumnMeta`, `SearchResult`,
`SearchHit`; errors `ChaiError`, `ConfigurationError`, `ClickHouseConnectionError`,
`InvalidIdentifierError`, `QueryError`, `SchemaInferenceError`, `SchemaMismatchError`,
`RecordValidationError`, `IngestError`, `SearchError`, `DimensionMismatchError`.

## Design decisions and tradeoffs

### Ingest: "just hand it dicts", without silent corruption

`client.ingest(table, records, *, on_conflict="widen", on_invalid="raise", extra_columns="error", order_by=(), batch_size=10_000)`
([spec](docs/specs/ingest.md))

- **Two paths, picked by whether the table exists.**
  - *New table:* infer a schema from the whole batch (order-independent), validate every record,
    and only then `CREATE TABLE ... ENGINE = MergeTree`. A rejected batch leaves nothing behind.
  - *Existing table:* never infer and never `ALTER`. The server's `system.columns` is the
    contract. Schema evolution is deliberately out of scope.
- **Inference is conservative.** Strings are never parsed into dates or numbers (the main source
  of silent corruption). Mixed types widen to `String`, a `dict` becomes JSON text, naive
  datetimes are assumed UTC, and float lists become `Array(Float32)` embeddings (`Array(Float64)`
  when a value is beyond Float32 range).
- **No silent decisions.** Every choice is an `InferenceDecision` on the report. Lossy ones are
  WARNINGs, also sent to the `chai.ingest` logger. `on_conflict="error"` turns any warning into
  `SchemaInferenceError` for callers who'd rather fail than guess.
- **Validation is strict and complete.** `"1"` never goes into an `Int64`; only bool→int,
  int→float and date→datetime are accepted. Every bad row is collected, not just the first.
  `on_invalid="raise"` rejects the batch with all errors; `"skip"` writes the valid rows and
  returns the rest in `report.rejected`.
- **Missing values are decided, not left to the driver.** A required column that's absent gets a
  `RowError` rather than a silent `0` or `''`. Types chai doesn't validate (`Map`, `Enum`,
  `IPv4`, ...) pass through to the server, but a missing value in them is still mapped to NULL,
  `[]` or `{}`, or rejected, as each type requires.
- **Chunked, not atomic.** If chunk N fails, earlier chunks stay. `IngestError.rows_written` says
  how many rows landed. There's no rollback or idempotency key, so retry only the remainder.
- **`order_by` is checked before any DDL.** Unknown, duplicate, `Nullable` or array columns
  raise `SchemaInferenceError`. Without it we use `ORDER BY tuple()` and say so in an INFO
  decision: correct, but no primary-index pruning.
- **What the caller learns.** `rows_received`/`rows_written`, `created_table`, `schema`,
  `decisions`, `warnings`, `rejected`, and `summary()`: a compact text for logs or an LLM.
  `client.drop_table(table)` is the validated, quoted way to clean up.
- **Deliberately omitted:** schema evolution, upserts and dedup, streaming inserts (the batch is
  held in memory so it can be validated before any write), string parsing, a `JSON` column type,
  and a pandas/Arrow fast path.

### Query: an output contract for LLM callers

`client.query(sql, params=None, *, max_rows=500, max_tokens=None, max_cell_chars=2000, readonly=True, vector_mode="elide")`
([spec](docs/specs/query.md))

- **JSON-only values.** `json.dumps(result.rows)` can't fail. `Decimal` becomes a string (keeps
  precision), datetimes become ISO-8601, and `NaN`/`inf` become `null` with a note.
- **Stable column types.** If any `Int64` value is beyond ±(2^53−1), the *whole column* is
  returned as strings. A column that is sometimes an int and sometimes a string is the worst
  outcome for a consumer.
- **Token-aware formatting.** Float32 is rounded to 7 significant digits (the driver turns `0.1`
  into `0.10000000149011612`). Embeddings longer than 32 elements become `"<vector dim=1536>"`,
  since a 1536-dim vector costs about 8k tokens and tells a model nothing.
- **Bounded by construction.**
  - *Rows:* we send `max_result_rows = max_rows + 1` with `result_overflow_mode='break'`. Seeing
    the extra row is how we know the result was cut.
  - *Transfer:* `break` is only checked between blocks. Measured on 25.8, a 50k-row `SELECT` with
    `max_rows=100` came back **whole**. So we also cap `max_block_size` at
    `max(max_rows + 1, 8192)`: the same query now ships 8,192 rows, at a cost of about 20% on a
    100M-row `GROUP BY`.
  - *Tokens and cells:* an optional `max_tokens` budget (a `len/4` heuristic, pluggable via
    `token_counter=`) and a `max_cell_chars` cut for giant strings.
  - `truncated`, `truncation_reason` and `row_count` are always set, and `to_llm_context()` states
    truncation in words, so a model can't mistake a partial result for a complete one.
- **Read-only by default.** `readonly=2`, not `1`: it rejects writes and DDL but still allows the
  limit settings above. `readonly=False` opts out.
- **Errors an agent can act on.** `QueryError` keeps the ClickHouse code and reduces the message
  to `Code: 62. DB::Exception: Syntax error ... (SYNTAX_ERROR)`, with no HTTP wrapper or stack
  trace, so it can go straight back to the model.
- **Also:** empty results keep their column names (via `DESCRIBE`), non-UTF-8 strings are
  base64-encoded with a note, every coercion is listed in `result.notes`, and there are four
  renderers (`to_records`, `to_json`, `to_markdown`, `to_llm_context`).
- **Limitation:** a `SETTINGS` clause inside the caller's SQL overrides our limits. `readonly=2`
  and the client-side slice still hold. Rejecting it would mean parsing SQL; the fix belongs on
  the server ("What I'd build next", item 2).
- **Deliberately omitted:** streaming or pagination, SQL rewriting (no auto-`LIMIT`), and a real
  tokenizer dependency.

### Search: exact cosine top-k with actionable errors

`client.search(table, vector, *, k=10, embedding_column="embedding", columns=None, filters=None, vector_mode="elide")`
([spec](docs/specs/search.md))

- **Exact, not approximate.** `ORDER BY cosineDistance(...) LIMIT k` over a full scan, with
  `score = 1 − distance`. Exact results and zero tuning, at O(rows) per query: fine up to roughly
  millions of rows.
- **Everything checkable is checked before the first query.** `k` in 1..10,000; a non-empty
  vector of finite numbers with a non-zero norm. The norm is also checked in the *column's*
  precision: in a Float32 column, `[1e-30, …]` squares to 0 and `[1e20, …]` overflows, which
  would give no hits or an arbitrary ranking (measured on 25.8). Both raise `SearchError`.
- **Actionable errors.** A missing table or column, or an embedding column of the wrong type,
  is a `SearchError` naming the actual type. A one-row probe turns a dimension mismatch into
  `DimensionMismatchError(expected, got)` rather than a ClickHouse array error.
- **Bad stored rows are excluded, not fatal.** Rows with a wrong-length or zero-norm embedding
  (a failed embedding call stored as `[]`) are filtered in SQL rather than failing the query.
- **Equality filters only, always bound.** `{"category": "docs"}`, `None` for `isNull`, a list
  for "any of". There's deliberately no raw `where=` string: it would be an injection footgun in
  an SDK made to be driven by LLMs.
- **LLM-safe hits.** Records go through the same coercion as `query()`, and the embedding column
  isn't selected unless asked for.
- **Deliberately omitted:** an approximate (HNSW) index, metrics other than cosine, score
  thresholds, hybrid search and pagination. Excluded rows aren't counted, and a stored embedding
  whose norm overflows always scores 0.

### Logging: silent unless you opt in, and never values

The SDK only adds a `NullHandler`. Turn it on with
`logging.getLogger("chai").setLevel(logging.DEBUG)` plus a handler
([spec](docs/specs/architecture.md#logging)).

- **What you get:** DEBUG from `chai.transport` for every statement (SQL, parameter *names*,
  settings, `query_id`, elapsed time, rows); DEBUG outcomes from `chai.query` and `chai.search`;
  INFO from `chai.ingest` for DDL and rows written; WARNING for lossy inference decisions.
- **What you never get:** parameter values, row data, embeddings, credentials or ClickHouse
  error text (it can echo a value). The full text is still on the exception you catch.
- **Correlation:** every statement carries a generated `query_id`, returned in
  `result.stats["query_id"]`, so a log line can be matched to `system.query_log`.
- **Cost:** about 3.7 µs per statement with DEBUG off, about +13% on the in-memory benchmark,
  against a ≤10% budget (1,000 queries through the fake transport, logging off). The miss was measured, disclosed and accepted
  ([plan 004](docs/plans/004-logging.md)).

## Known limitations and deliberate omissions

Each operation above lists its own omissions. This section covers what cuts across them.

- **Review findings.** The first fresh-context review of v1 found 5 important bugs and 6 smaller
  issues, each reproduced. All were closed in [change 003](docs/plans/003-v1-review-fixes.md):
  eight code fixes (each from a failing test), one documented limitation (the `SETTINGS`
  override) and two documentation corrections. The
  [review log](docs/plans/001-sdk-v1.md#review-log) has every disposition.
- **Open issues**, left open on purpose because they're outside the take-home's scope
  ([review log](docs/plans/004-logging.md#review-log)). Both are about log formatting only:
  - **L12:** with `extra_columns="ignore"`, a dropped record key is logged unescaped at WARNING,
    so a key containing a newline can split a log line. It's a key, never a value.
  - **L14:** non-string parameter keys are `str()`-ed in the DEBUG line. The driver rejects them
    anyway.
- **Single node only.** Plain `MergeTree`, with no `ON CLUSTER` or `Replicated*` tables.
- **No async client and no retry policy.** Timeouts are fixed at 10 s (connect) and 60 s
  (query). Retries are left to the caller, because retrying an ingest isn't idempotent.
- **Pure-Python data path.** Fine for agent-sized batches (thousands of rows); not a bulk loader.
  Use the driver's Arrow/pandas inserts for millions of rows.
- **Logging, but no metrics or tracing**, and callers can't supply their own `query_id`.
- **No pydantic.** The results are outputs the SDK builds from checked data, so validating them
  again adds nothing. For record validation, the schema is only known at runtime, pydantic's
  lenient conversion (`"1"` → `1`) breaks the "never parse strings" rule, and it would add a
  compiled dependency that often conflicts in AI stacks. We give up its faster validator on very
  large batches.
- **Not verified:** TLS and ClickHouse Cloud, a server timezone other than UTC, very large
  inserts, concurrent writers to the same table, and server versions other than 25.8.

## What I'd build next

In priority order: the gaps a real AI-backend user would hit first.

1. **Approximate vector search.** Opt-in HNSW index support (`search(..., approximate=True)`),
   with exact search kept as the reference for recall tests. It's experimental on 25.8, which is
   why v1 stays exact.
2. **Server-enforced limits for agent users.** A settings profile with constraints for the user
   an LLM queries as. It closes the `SETTINGS` bypass without parsing SQL.
3. **Agent integration.** `query` and `search` as tool definitions or an MCP server, and pydantic
   models accepted as records via `model_dump()`.
4. **A pipeline path next to the LLM path.** `iter_query()` streaming without LLM limits, and a
   columnar Arrow/pandas ingest.
5. **Idempotent ingest.** A per-chunk `insert_deduplication_token`, so a retried batch doesn't
   duplicate rows that already landed.
6. **Opt-in schema evolution.** `evolve="add_columns"`, with every addition reported as an
   `InferenceDecision`.
7. **Evals of the LLM-facing output.** Measure whether a model answers correctly from
   `to_llm_context()`, especially on truncated results, and tune the defaults from that.
8. **Async client and a server-version matrix** (current LTS releases plus ClickHouse Cloud) in CI.

## AI workflow

Built with Claude Code: Claude Opus 5.5 coordinated, and Claude Sonnet 5.5 subagents did most of
the v1 implementation. Every session, including what I accepted, changed and rejected, is logged
in [`docs/AI_WORKFLOW.md`](docs/AI_WORKFLOW.md).

```mermaid
flowchart LR
    I["Intent<br/>docs/intents/"] --> S["Spec diff<br/>docs/specs/"] --> P["Plan + Proof<br/>docs/plans/"] --> B["Build<br/>(tests first for bugs)"] --> G["/gate<br/>verifier ∥ reviewer"] --> H{"Code owner"}
    H -- accept --> C["Commit"]
    H -- changes --> B
```

- **Plan before code.** The brief became a written design (type lattice, query output contract,
  search design, test matrix). Open questions were settled *before* delegation, so parallel
  agents couldn't each invent their own answer.
- **Delegation by file ownership.** Five subagents worked in three dependency waves, and no two
  edited the same file region. The coordinator ran the full suite between waves.
- **Gated changes after v1.** Each change has an intent, a spec diff and a plan with a Proof
  section, and I accept each one. `/gate` then runs a fresh-context `verifier` and a `reviewer`
  (against [`REVIEW.md`](REVIEW.md)) in parallel before my final accept.
- **Enforced, not just asked.** A Stop hook blocks a code-changing Claude Code turn from ending
  while `make check` fails (up to three times). CI on GitHub runs the same targets and is green.
  [`AGENTS.md`](AGENTS.md) holds the commands, the invariants and a list of "things Claude gets
  wrong", seeded from real mistakes.

**What I changed or rejected**
- Switched the scaffold from hatchling and pip to uv (`uv_build`, a lockfile, a 3.10 pin).
- The integration agent found that `break` doesn't bound the transfer and proposed documenting
  it. The coordinator benchmarked block sizes and added the `max_block_size` cap instead.
- I accepted the agent's pushback against an empty `docs/evals/` folder: the playbook's evals
  test the agent setup, not the SDK.
- I triaged review findings in writing (fix, document or dismiss, with a reason), and I decided
  to keep the last two logging nits out of scope rather than grow the take-home. The third
  deferred finding (L13, a non-string table name escaping as `AttributeError`) broke the "only
  `ChaiError` escapes" rule, so I had it fixed after all.

**What the AI got wrong, and what caught it**
- **The fake transport encoded beliefs, not facts.** 9 bugs passed 650 unit tests and failed
  only against real ClickHouse. Since then, anything that depends on driver behaviour gets an
  integration test.
- **Fresh-context review found real bugs.** 5 important bugs and 6 smaller issues in v1. Two of
  them made README claims false: R1 (important) and N2 (a nit).
- **Fixes need review too.** The 003 fix for pass-through types caused a regression the reviewer
  caught twice; the agent reverted its own design rather than patch a type-name list. The
  workflow tooling (002) needed three gate runs, and the logging change (004) four.
- **Measured, not recalled.** Server and driver behaviour was probed on 25.8, which turned up
  three new findings: an overflowing query-vector norm made ranking arbitrary (fixed), an
  overflowing stored norm always scores 0 (documented), and the driver stores `None` in a
  `Dynamic` column as the string `'NULL'` (guarded).

**Limits of the process.** v1's intent, spec and plan were reconstructed after the build, and are
labelled as such. For 003 I let the agent collapse the stage gates into one end-of-change review.
There are no evals of the LLM-facing output yet.

## License

[MIT](LICENSE).
