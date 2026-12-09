# AGENTS.md

Operating instructions for coding agents working in this repo. Humans should start with `README.md`.

`chai` is a lightweight Python SDK for using ClickHouse in AI apps. It has three operations:
`ingest` (with schema inference), `query` (LLM-safe output), and `search` (cosine top-k).
This is a take-home assessment: reviewers grade engineering judgment, API ergonomics, failure handling, and documented tradeoffs.

## Sources of truth

- `docs/PLAN.md`: the design (type lattice, query output contract, search design), the test matrix, and the phase checklist. **Read the relevant section before implementing anything.** If you diverge from it, update it in the same change.
- `README.md`: the graded deliverable. Rationale and tradeoffs live there, not here.
- `docs/AI_WORKFLOW.md`: a log of AI-assisted sessions. Add an entry for meaningful work.

## Commands

The toolchain is uv. Never use bare `pip` or `python`, and never edit `uv.lock` by hand.

```bash
uv sync                                  # install / refresh .venv from uv.lock
uv run pytest -m "not integration"       # unit tests, no Docker needed
docker compose up -d --wait && uv run pytest   # also runs integration tests
make check                               # ruff lint + format check, mypy --strict, pytest
make test-matrix                         # unit tests on Python 3.10–3.13
make format                              # ruff format + autofix
uv add <pkg> / uv add --dev <pkg>        # dependencies (runtime deps need a README justification)
```

## Layout

```
src/chai/
  client.py        Client facade only; no logic, it delegates to the modules below
  ingest.py        orchestration: load-or-infer schema -> validate -> DDL -> chunked insert
  schema/          types.py (ColumnType), inference.py (lattice/merge), validation.py
  query.py         coerce_result() is pure; run_query() does I/O
  search.py        cosineDistance SQL + vector/dimension validation
  models.py        public frozen result dataclasses
  errors.py        ChaiError hierarchy
  transport.py     Transport Protocol + the only clickhouse_connect usage
  _sql.py          identifier validation/quoting
tests/unit/        FakeTransport-based, always run
tests/integration/ real ClickHouse, marked `integration`, auto-skip when unreachable
examples/           quickstart.py (README snippet), end_to_end.py, sample_data.py (shared
                    records/query_vec); all must stay runnable against docker compose
```

## Invariants (do not break)

1. **Python 3.10 compatible.** `.python-version` pins 3.10 deliberately. Don't use `StrEnum`, `typing.Self`, `tomllib`, `except*`, or `ExceptionGroup`. Every module starts with `from __future__ import annotations`.
2. **No value ever goes into SQL as text.** Bind values as server-side parameters (`{name:Type}` + `params`). Identifiers go only through `_sql.quote_identifier` / `quote_table`.
3. **All I/O goes through `Transport`.** `clickhouse_connect` is imported only in `transport.py`. Library code must not touch `Client._transport` internals beyond the Protocol.
4. **Only `ChaiError` subclasses escape the SDK.** Wrap driver/stdlib errors with `raise ... from exc`, and keep the ClickHouse error code on `QueryError`.
5. **Return types are frozen dataclasses from `models.py`.** No driver objects in public results. Query rows contain only JSON values (`None|bool|int|float|str|list|dict`).
6. **No silent decisions.** Any inference choice the caller didn't make explicitly (widening, nullability, JSON-serialising dicts, UTC assumption, ...) produces an `InferenceDecision`. Anything lossy is `Severity.WARNING`.
7. **Collect, don't stop at the first error.** Validation reports every bad row (`RowError`), not only the first.
8. **Public API = `chai.__all__`.** Adding or renaming a public name means updating `__init__.py`, the README, and `test_public_api_exports`.
9. **One runtime dependency** (`clickhouse-connect`). Adding another needs a justification in the README.

## Testing conventions

- Each behavior in `docs/PLAN.md` §5 gets a unit test. Prefer `pytest.mark.parametrize` over copy-pasted tests.
- Unit tests use the `fake` (`FakeTransport`) and `client` fixtures from `tests/conftest.py`. Assert on the SQL, params, and settings recorded in `fake.calls`, not just on return values.
- Integration tests: `pytestmark = pytest.mark.integration`, use `live_client` and a unique `table_name`, and clean up after yourself.
- Keep pure logic (inference, coercion, truncation) free of I/O so it can be tested without fakes.

## Definition of done (per phase/change)

- `make check` is green. Run `make test-matrix` if you touched typing or syntax.
- Tick the phase checkbox in `docs/PLAN.md`. Resolve or update any "Open questions" you settled.
- If behavior, a default, or a tradeoff changed, update the matching README section.
- Append to `docs/AI_WORKFLOW.md`: what was generated, what was accepted, and what was changed.
- Don't commit or push unless asked.
