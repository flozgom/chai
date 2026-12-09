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
