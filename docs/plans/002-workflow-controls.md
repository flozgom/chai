# Plan 002: workflow controls

> **Status:** accepted by the code owner on 2026-12-09; building. Reads [intent 002](../intents/002-workflow-controls.md).
> **Spec diff:** `docs/specs/architecture.md` gets one "Enforcement" ground rule. No SDK behaviour changes.

## Files and order

| # | File | What |
|---|---|---|
| 1 | `.claude/hooks/stop-gate.sh` | The Stop hook. It exits 0 if `stop_hook_active` is true (no loops) or if `git diff --quiet HEAD -- src tests examples` shows no code changes, tracked or untracked. Otherwise it runs `make check`; on failure it prints the last 40 lines to stderr and **exits 2**, which blocks the stop and feeds the output back to Claude. |
| 2 | `.claude/settings.json` | Registers the hook under `hooks.Stop`. Written via the `update-config` skill. Committed, so it applies to the whole team; `settings.local.json` stays ignored. |
| 3 | `.claude/skills/gate/SKILL.md` | `/gate`: (a) run the verifier and reviewer in parallel on the staged diff; (b) print one summary (verification line, command evidence, findings table, blockers); (c) ask "accept / changes"; (d) on accept, commit with a message listing the evidence. It never commits otherwise and never edits code. |
| 4 | `.github/workflows/ci.yml` | Jobs: **check** (setup-uv, `uv sync`, `make lint`, `make typecheck`, `make test-unit`); **matrix** (`make test-matrix`); **integration** (a `clickhouse/clickhouse-server:25.8` service with the same env and healthcheck as `docker-compose.yml`, then `make test-integration` with `CHAI_REQUIRE_CLICKHOUSE=1`, so a missing server fails instead of skipping). Action versions are pinned. |
| 5 | `docs/specs/architecture.md` | One ground rule: checks are enforced by the Stop hook (in session), `/gate` (at approval) and CI (on push). |
| 6 | `AGENTS.md` | Verification section: mention the hook and `/gate`, and add the hook's subfolder limitation. Keep it to one page. |
| 7 | `README.md` | Quickstart: one line saying CI runs the same `make` targets. No CI badge until a remote exists, because a badge for a workflow that never ran would be false. |
| 8 | `docs/AI_WORKFLOW.md`, this plan | Session log; Proof results; tick the boxes. |

1–3 are one unit (the controls) and 4 is independent. **No parallel agents:** the change is small and 5–8 touch shared docs.

## Risks

| Risk | Mitigation |
|---|---|
| The hook loops forever | The `stop_hook_active` guard; proven by a scripted call (Proof 3) |
| The hook makes every turn slow | Skipped when no code changed; `make check` takes about 2 s |
| The hook is silently not running (session started in a subfolder, or settings not loaded) | Documented in AGENTS.md; CI is the backstop |
| CI ClickHouse service differs from local | Same image tag, env and healthcheck as `docker-compose.yml` |
| A CI workflow that never ran is "green" only on paper | Lint it locally with actionlint; Proof says honestly that the first real run happens after the push |
| `/gate` commits without consent | The skill's text requires an explicit accept; the reviewer checks this |

## Proof

1. **Hook blocks red checks:** in a throwaway git worktree with one deliberately failing assertion in `src/`, piping `{"stop_hook_active": false}` to the hook gives exit **2**, with `make check` failure text on stderr.
2. **Hook passes green and no-op turns:** a clean tree gives exit 0 without running checks; code changed and green gives exit 0.
3. **No loop:** `{"stop_hook_active": true}` with a failing tree gives exit 0.
4. **Settings valid:** `.claude/settings.json` parses, and the hook path is executable.
5. **CI lint:** `actionlint` on `.github/workflows/ci.yml` passes. The commands it runs are exactly the `make` targets, which pass locally (paste the output).
6. **`/gate` works:** use `/gate` to approve this very change. Project skills register at session start, so if it isn't available as `/gate` yet, follow `SKILL.md` step by step and say so.
7. **Unchanged SDK:** `make check` passes with 763 tests; no file under `src/` or `tests/` is changed.

## Phases

- [x] Code owner accepts intent, spec diff and plan (2026-12-09)
- [ ] Build 1–3 (hook, settings, `/gate`); Proof 1–4
- [ ] Build 4 (CI); Proof 5
- [ ] Docs 5–8; Proof 7
- [ ] `/gate` (Proof 6); code owner approves; commit

## Review log

(empty)
