# AI workflow log

This log is the raw material for the README's "AI workflow" section. Add one entry per session.

## Session 1: planning and scaffold (2026-12-09)

- **Tool:** Claude Code (Claude Opus 5.5).
- **Prompt:** the full assessment brief, plus "plan and set up the scaffold".
- **Produced:**
  - `docs/PLAN.md`: type lattice, query output contract, search design, and test matrix.
  - Package layout, `pyproject.toml`, `docker-compose.yml`, and `Makefile`.
  - Implemented pieces: the transport seam, the error hierarchy, the result models, and identifier quoting.
  - Stubs for the three operations.
- **Follow-up prompt:** "can we do it based on modern package repo such as uv".
- **Follow-up prompt:** create AGENTS.md / CLAUDE.md for coding agents.
  - `AGENTS.md` is the tool-agnostic source of truth: commands, invariants, and definition of done.
  - `CLAUDE.md` just imports it (`@AGENTS.md`).
  - Rationale stays in the README and PLAN. Agent instructions stay operational, to avoid drift.
- **Accepted:** _TODO_

## Session 2: implementation by a coordinator and subagents (2026-12-09)

- **Setup:** Claude Opus 5.5 acted as coordinator. The implementers were 5 Claude Sonnet 5.5 subagents (cheaper), launched in dependency waves so no two agents ever edited the same lines.
  - **Wave 1 (parallel):** schema inference and validation; query output contract.
  - **Wave 2 (parallel):** ingest orchestration; vector search.
  - **Wave 3:** integration tests against real ClickHouse 25.8, plus the end-to-end example.
- **Coordinator work before delegating:**
  - Settled the open questions as binding decisions (PLAN §6b): Decimal, `max_cell_chars`, `drop_table`, missing-column semantics, strict validation.
  - Wrote the shared `_introspect.describe_table` helper, so two parallel agents wouldn't each invent one.
  - Gave each brief exact file and section ownership plus an interface contract.
  - Staged a git baseline after each wave, to review agent diffs.
- **Coordinator verification between waves:** ran the full suite after each wave, spot-checked inference output by hand, and reviewed the riskier transport changes. The DDL check reuses the driver's own `is_command`, so we don't parse SQL ourselves.
- **What the integration wave caught** (9 bugs the 650 unit tests missed):
  - Empty results lost their columns.
  - DDL through `query()` returned a fake summary row.
  - The driver silently hex-encoded non-UTF-8 strings.
  - Syntax-error messages carried a 2 kB grammar dump.
  - UTC datetimes came back as naive.
  - Float32 score noise.
  - The others are listed in PLAN's "Phase 6 notes".
  - Lesson: a fake transport can only check against what we *believe* the driver does.
- **Changed by the coordinator:**
  - The integration agent measured that `result_overflow_mode='break'` is block-granular: a 50k-row result was shipped whole for `max_rows=100`.
  - Its fix was documentation only. I benchmarked `max_block_size` (101 / 1024 / 8192 / default) and added a capped `max_block_size` (floor 8192). That bounds the transfer to 8,192 rows at about 20% cost on heavy aggregations; at 101 the slowdown was about 10x.
- **Rejected:** nothing wholesale. Every subagent deviation was recorded in PLAN with its reason and reviewed.
- **Changed or rejected:**
  - The first scaffold used hatchling, pip, and `[project.optional-dependencies]`.
  - It was switched to uv: the `uv_build` backend, a PEP 735 dependency group, `uv.lock`, and `.python-version` pinned to 3.10.

## Session 3: adopting the AI-native SDLC playbook (2026-12-09)

- **Prompt:** follow the pattern in Anthropic's "The AI-native SDLC playbook"
  (claude.com/resources/articles/the-ai-native-sdlc-playbook).
- **Process:**
  - A web-fetch subagent summarised the article.
  - The coordinator mapped its six stages (Plan → Design → Build → Test → Deploy → Maintain) onto this repo and presented the gaps.
  - The human chose: retrofit the v1 chain, *labelled as reconstructed*; the agent commits at each gate; REVIEW.md plus verifier and reviewer subagents.
  - The human declined hooks, CI and evals for now.
- **Generated:**
  - A baseline commit `382eeea` (the repo had no commits, so there was no audit trail).
  - `docs/PLAN.md` split into `intent/001-sdk-v1/{intent,spec,plan}.md`, with content moved, not rewritten. The spec gained the "flagged concerns" table; the plan gained a Proof section mapping claims to tests.
  - `REVIEW.md`: three passes, at most five nits, a do-not-report list, and dismissals recorded.
  - `.claude/agents/verifier.md` and `reviewer.md`: report-only, fresh context, Sonnet.
  - `AGENTS.md` rewritten to fit on one page, with the gated workflow, a verification block with healthy outputs, and "Things Claude gets wrong", seeded from real v1 mistakes.
- **Honest gaps:**
  - v1 was built before the gates existed. Intent, spec and plan were reconstructed, not accepted up front.
  - v1 code had not had a fresh-context review until this session.
  - The playbook's Deploy and Maintain controls (hooks, CI, evals, detection) are not adopted. The reason is take-home scope, not oversight.
- **Layout revision, at the human's request, before the gate was accepted:**
  - Moved from per-change folders (`intent/001/{intent,spec,plan}.md`) to per-type folders under `docs/`: `docs/intents/`, `docs/specs/`, `docs/plans/`. The repo root keeps only README/AGENTS/CLAUDE/REVIEW.
  - **Deliberate departure from the playbook:** specs are *living* (`architecture`, `ingest`, `query`, `search`) instead of one per change. Intents and plans are history; a spec should describe current behaviour. The spec gate therefore reviews a diff, and code docstrings can cite a stable spec path.
  - The human suggested `docs/evals/`. The coordinator pushed back: the playbook's evals test the *agent setup*, not the SDK, so an empty folder would read worse than none. They're left out for now.

## Session 3, continued: README limitations and roadmap (2026-12-09)

- **Prompt:** add the README's "Known limitations and deliberate omissions" and "What I'd build next".
- **Generated:**
  - **Open issues:** the reviewer's findings are disclosed in the README until 003 fixes them. Two README claims are currently false (R1 strict String validation; N2 filter names), and a graded README shouldn't hide that.
  - **Cross-cutting omissions:** single node, no async, no retry policy, pure-Python data path, no observability, no pydantic.
  - **"Not verified":** TLS/Cloud, non-UTC timezone, large inserts, concurrent writers, other server versions.
  - **Roadmap:** nine items, in priority order.
- **Verified before writing:**
  - Every ClickHouse or driver feature named in the roadmap was checked: `insert_deduplication_token`, `async_insert`, and the vector similarity index (still behind `allow_experimental_vector_similarity_index`) on server 25.8.33.6; `asyncclient` in clickhouse-connect 1.14.
  - The "no retries, fixed timeouts" claims were checked against `config.py` and `transport.py`.
