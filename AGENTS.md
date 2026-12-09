# AGENTS.md

`chai`: a lightweight Python SDK for ClickHouse in AI apps, offering `ingest` (schema inference), `query`
(LLM-safe output) and `search` (cosine top-k). It's a graded take-home, so judgment, ergonomics,
failure handling and documented tradeoffs matter. Humans start with `README.md`.

## Workflow (AI-native SDLC)

Every change `NNN-slug` passes through **human gates**. The code owner accepts each artifact
before the next stage reads it, and the agent then commits it.

1. **`docs/intents/NNN-slug.md`:** problem, outcome, affected users/systems, constraints, open questions.
2. **`docs/specs/*.md`** (living: `architecture`, `ingest`, `query`, `search`): edited in place, so the spec gate reviews the diff. It covers design plus flagged concerns; the human reviews it but doesn't write it.
3. **`docs/plans/NNN-slug.md`:** files, order, risks and **Proof** (which tests prove it). Someone who never saw the conversation should be able to implement from it. **If you depart from the plan, update it in the same commit.**
4. **Build**, then **`/gate`**: it runs the `verifier` (fresh context, report-only) and the `reviewer` (against `REVIEW.md`) in parallel on the staged change, prints one summary and asks the human. The agent commits only on "accept". The agent that wrote the code never approves it.

**Bug fixes:** write the failing test first, confirm it fails for the expected reason, and commit it. Then fix the **code**, never the test.
**Parallel agents:** only on disjoint files. Tasks that share files run one after another.
**Active:** none. Changes 001–003 are done; the next candidates are in README "What I'd build next". The log of AI sessions is `docs/AI_WORKFLOW.md`.

## Commands (uv only; never bare `pip`/`python`; never hand-edit `uv.lock`)

`uv sync` · `make check` (ruff + `mypy --strict` + all tests) · `make test-matrix` (3.10–3.13) ·
`make format` · `docker compose up -d --wait` (integration tests, examples) · `make quickstart` ·
`make example` · `uv add [--dev] <pkg>` (a runtime dependency needs a README justification).

## Verification: before reporting any task complete, run these and paste the output

| Command | Healthy output ends with |
|---|---|
| `make check` | `All checks passed!` · `Success: no issues found in N source files` · `N passed` |
| `make test-matrix` (if typing or syntax touched) | `N passed, M deselected`, four times |
| `make quickstart` / `make example` (if public API or examples touched) | the report, the table and the hits, with no traceback |

If a test fails, fix the code, not the test. Never skip, xfail or delete a failing test.

**Enforced, not just asked:** a Stop hook (`.claude/hooks/stop-gate.sh`) runs `make check` when the turn changed code (`src/`, `tests/`, `examples/`, build files; edits, new files or commits) and blocks the turn from ending while it fails, up to 3 times, feeding the failure back. A turn that deliberately ends red (a bug fix's failing test) gets blocked, so finish the fix in the same turn. The hook loads from `.claude/settings.json`, so it only applies to sessions started at the repo root. It compares the working tree, so two sessions editing the same checkout can trip each other's hook: use a worktree each. CI runs the same targets on every push.

## Invariants

1. Python 3.10: no `StrEnum`, `Self`, `tomllib`, `except*`. Every module starts with `from __future__ import annotations`.
2. Values are always bound (`{name:Type}`). Identifiers go only through `_sql.quote_identifier`/`quote_table`.
3. All I/O goes through `Transport`. `clickhouse_connect` is imported only in `transport.py`.
4. Only `ChaiError` subclasses escape, via `raise ... from exc`, with the ClickHouse code kept on `QueryError`.
5. Results are frozen dataclasses from `models.py`. Rows contain JSON values only.
6. No silent decisions: every inference choice becomes an `InferenceDecision`. Anything lossy is a WARNING.
7. Validation collects every bad row, not just the first.
8. Public API = `chai.__all__`, kept in sync with README and `test_public_api_exports`.
9. One runtime dependency (`clickhouse-connect`).
10. Never log values: parameter values, rows, embeddings, credentials or ClickHouse error text. Log only names, counts, error codes and `query_id` (spec: architecture, "Logging").

**Tests:** unit tests use `fake`/`client` from `tests/conftest.py` and assert on the SQL, params
and settings in `fake.calls`. Integration tests are marked `integration` and use `live_client`
plus a unique table, cleaned up afterwards.

## Things Claude gets wrong (seeded from v1; when a mistake happens twice, add it here)

- **Running bare `python3`.** pyenv rejects the `.python-version` 3.10 pin. Use `uv run python`.
- **Trusting `FakeTransport` about the driver.** 9 v1 bugs only showed up against real ClickHouse. Anything that depends on values the driver returns needs an integration test.
- **Assuming `result_overflow_mode='break'` stops at N rows.** It's block-granular (`docs/specs/query.md`).
- **Stating ClickHouse version features or settings from memory.** Verify against the running server, or say it's unverified.
- **Rewriting whole shared files during parallel work.** Use small, targeted edits instead.
