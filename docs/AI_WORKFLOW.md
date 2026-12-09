# AI workflow log

This log is the raw material for the README's "AI workflow" section. Add one entry per session.

> References to `docs/PLAN.md` (e.g. "PLAN §6b", "Phase 6 notes") point to the pre-SDLC plan. It was split into `docs/intents/`, `docs/specs/` and `docs/plans/` in Session 3 and is recoverable with `git show 382eeea:docs/PLAN.md`.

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
- **Accepted** (recorded after the fact, in Session 4): the plan and the scaffold, after the switch to uv described under Session 2.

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

## Session 4: status review, then change 003 (2026-12-09)

- **Prompt:** "evaluate the status of the project according to the take-home assignment", then "fix the relevant issues".
- **Evaluation:** ran `make check`, the matrix, both examples, a fresh-clone pass and a wheel build. Mapped the result against intent 001's deliverables.
  - **Gaps found:** the README "AI workflow" section is still a TODO, and 5 Important review findings were still open.
  - **Recommendation:** do 003 before 002, because open correctness bugs weigh more than the workflow controls. The code owner agreed by asking for the fixes.
- **Process followed:** intent 003 → spec diffs (ingest, query, search) → plan 003 → failing tests (53 red, each checked for the expected reason) → fixes → `make check`/matrix/examples → verifier and reviewer subagents.
  - **Gates collapsed at the human's request:** "fix the relevant issues" was taken as the go-ahead to build. Intent, spec and plan are reviewed *together with* the code at the end.
  - Nothing is committed until the code owner accepts.
- **Measured instead of assumed (AGENTS.md):** before writing N3's test, the coordinator probed `cosineDistance` on the running 25.8 server.
  - The bug was wider than reviewed. Underflow happens on the *squared* norm (`[1e-30, …]` is representable in Float32 but its norm is 0).
  - **New finding N3b:** squared-norm overflow makes every distance 1.0, an arbitrary ranking with no error.
  - **New finding S1:** the stored-row twin of N3b. Documented, not fixed.
- **Design calls the agent made, flagged for the code owner:**
  - **R1:** non-string values in existing `String` columns are stored as text with a WARNING rather than rejected. This matches the new-table path and keeps the shared validator's contract.
  - **R4:** WARNING only when Float32 narrowing *actually* changes a value. Checked with `array('f')` at C speed, so float32-native numpy embeddings stay INFO and still pass `on_conflict="error"`.
  - **R2 widened:** a required pass-through column absent from *every* record now fails too. It's the same silent `0.0.0.0` by a second path.
- **Tests edited, disclosed in plan 003:**
  - Two v1 tests asserted the INFO severity that R4 rules out.
  - One asserted that a `1e300` Float64 query vector is fine; on the server, every row scores 0.
  - Inputs were changed to keep each test's purpose; the old expectations aren't weakened. The third depends on the owner accepting N3b.
- **The agent's own mistakes, caught by the gate:**
  - A test setup bug: FakeTransport answers each `system.columns` query once.
  - `math.fsum` raises on overflow where `sum` returns inf.
  - A mypy shadowing error.
- **What the gates caught:**
  - **Verifier:** PASS, including an exact reproduction of the red run at HEAD.
  - **Reviewer:** one Important regression *introduced by this change*. R2's new default ("required") broke `JSON`/`Variant`/`Dynamic`, which accept NULL natively.
  - Fixed failing-test-first. Probing it on the server found a driver bug: `None` in `Dynamic` is stored as the string `'NULL'`. The reviewer's three nits were fixed or scoped in the docs.
  - **Lesson:** a new conservative default needs a sweep of the types it newly rejects, not just the ones it was meant to catch.
- **Second reviewer pass:** the RV1 fix was still incomplete (RV5).
  - Geo aliases and aggregate-function columns were rejected in the same way.
  - The coordinator reverted its own departure (pass-through columns absent from every record are left to the server again, as at HEAD) instead of growing a list of type names.
  - Taking a decision out of a brittle classifier beat extending the classifier. Two fresh-context reviews were needed to get there.

## Session 4, continued: change 002, workflow controls (2026-12-09)

- **Prompt:** "accept both plans 001 and 002 and apply them". By then the code owner had committed 003 themselves as `13584ee`, in one commit rather than the proposed three.
- **Acceptance was recorded and committed first** (`5846612`), as AGENTS.md requires: the code owner accepts, then the agent commits.
- **Built:**
  - `.claude/hooks/stop-gate.sh` and `.claude/settings.json`, written with the `update-config` skill.
  - `.claude/skills/gate/SKILL.md`.
  - `.github/workflows/ci.yml`.
  - The Enforcement text in the architecture spec, AGENTS.md and the README.
- **Verified before relying on it:**
  - The pinned GitHub Actions are the latest tags from `git ls-remote`, and their `action.yml` inputs were read, not recalled.
  - actionlint ran from its official image and was sanity-checked against a broken file.
  - The hook was proven in a throwaway worktree: it blocks red checks, passes green ones, and doesn't loop.
- **The hook caught the agent twice during its own proof:** two "harmless" edits the agent meant as green inputs weren't lint-clean. That's the control working as designed, on its author.
- **The first `/gate` sent the change back.** The reviewer found 4 Important flaws in the coordinator's own hook and skill:
  - Committing broken code slipped past.
  - Blocking was one-shot, so the AGENTS.md claim was false.
  - Leftover changes taxed Q&A turns.
  - There was no default-deny on the accept question.
  
  The coordinator redesigned instead of presenting known flaws for acceptance: a turn-start fingerprint (via `UserPromptSubmit`), bounded blocking, and a hardened `/gate`. Every scenario was re-proved, and a fresh gate was run.
- **The second gate sent it back again,** with two subtler Important findings:
  - A docs-only commit counted as a code change, because the fingerprint used HEAD's id.
  - The `/gate` tree pin covered the index, while the checks ran on the working tree.
  
  Both were fixed and re-proved (scenario H). Three gate runs on a ~250-line tooling change shows the value of a fresh-context reviewer: each pass found what the author's own tests were built not to see.

## Session 4, continued: plan 001 phase 7 (2026-12-09)

- **README "AI workflow"** was written from this log. Every claim was checked against the log before the gate, and one unsupported claim (who raised pydantic) was removed.
- **Fresh-clone pass:**
  - The README Quickstart was followed verbatim in a new clone, including `docker compose up` from the clone and `uv add` from a separate project.
  - Everything passed. One side effect: the compose file fixes `container_name`, so two checkouts can't both run ClickHouse at once.
- **Consistency fixes from the Session 4 evaluation:** the 3.13 classifier, `__future__` in the `__init__.py` files, and the stale PLAN references here.
- **Left to the human:** a `LICENSE` file (it needs a copyright line).
- **Follow-up:** at the code owner's request, an MIT `LICENSE` was added ("Copyright (c) 2026 Paco", from the git author name). `pyproject.toml` uses PEP 639 license fields; `uv build` ships the file and writes `License-Expression: MIT`.

## Session 4, continued: change 004, logging (2026-12-09)

- **Prompt:** "there is not any logging in the code, am I right?" The code owner then accepted each artifact in turn: intent, spec diff, plan.
- **Verified before specifying:** `query_id` support was probed on clickhouse-connect 1.14.0 and server 25.8.33.6. There's no driver argument, but the `query_id` setting works for `query`, `command` and `insert` (including under `readonly=2`), reaches `system.query_log` and is echoed in the summary. That turned an open question into a firm design decision.
- **Tests first:** 10 red and 2 guards, then green.
- **The fixture absorbed the wrapper.** When the `query_id` made 7 old tests fail, the fix went into `FakeTransport` (record the id separately), not into any test expectation.
- **A self-imposed budget was missed and disclosed rather than gamed:** about +13% (12.6–14.0% across the gate runs) against ≤ +10%. The coordinator first reported +11%; the verifier's re-measurement corrected it. A faster `os.urandom` id would still have missed the budget (~+12%), so `uuid4` was kept and the code owner accepted the miss.
- **Scope decision:** the code owner kept the remaining findings (L12–L14) out of scope for the take-home, and didn't open an intent 005 for work that wouldn't be built. They're disclosed under README "Open issues" instead, and plan 004's review log says "Deferred" rather than "Scheduled".

## Session 5: README trim and consistency pass (2026-12-09)

- **Prompt:** an evaluation against the brief found one departure: the "short README" was about 4,600 words and repeated the living specs. The code owner asked for a trim that keeps what matters, plus an architecture diagram.
- **What changed:** the README now gives each decision and its tradeoff, and links to `docs/specs/` for the full behaviour (about 2,750 words). It adds two Mermaid diagrams (architecture, gated workflow) and a public-API list (invariant 8). Docs only, so no intent or plan: like the licence commit, it went to the code owner's accept after `/gate`.
- **Stale statements fixed** (found by a fresh-context subagent preparing the code owner's interview notes): "CI hasn't run on GitHub" (it now runs green), the 004 overhead quoted as +11% here (it's about +13%), AGENTS.md "Active" listing only 001–003, and intent 003's status still "proposed".
- **L13 reconsidered.** Asked how the repo matches the brief, the agent named L13 as the one deferral worth revisiting: it broke invariant 4 ("only `ChaiError` escapes") and failure handling is graded. The code owner agreed. 10 tests were written and seen to fail (`AttributeError`, and `TypeError` for `bytes`) before a type guard in `_sql.check_table_name` made them pass. L12 and L14, log-formatting nits, stay deferred.
