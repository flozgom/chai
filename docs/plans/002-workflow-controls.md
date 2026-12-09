# Plan 002: workflow controls

> **Status:** done. Accepted by the code owner through `/gate` and committed as `310a210` (2026-12-09). Reads [intent 002](../intents/002-workflow-controls.md).
> **Spec diff:** `docs/specs/architecture.md` gets one "Enforcement" ground rule. No SDK behaviour changes.

## Files and order

| # | File | What |
|---|---|---|
| 1 | `.claude/hooks/stop-gate.sh` | The Stop hook (as built; see Departures). `turn-start` mode (on `UserPromptSubmit`) fingerprints the code. On Stop, if the fingerprint is unchanged the hook exits 0 without checks. Otherwise it runs `make check`; on failure it prints the last 40 lines to stderr and **exits 2**, which blocks the stop and feeds the output back to Claude, at most 3 times per turn. |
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
| The hook loops forever | A block counter, reset on a fresh stop: at most 3 blocks per turn (Proof 3) |
| The hook makes every turn slow | Skipped when no code changed; `make check` takes about 2 s |
| The hook is silently not running (session started in a subfolder, or settings not loaded) | Documented in AGENTS.md; CI is the backstop |
| CI ClickHouse service differs from local | Same image tag, env and healthcheck as `docker-compose.yml` |
| A CI workflow that never ran is "green" only on paper | Lint it locally with actionlint; Proof says honestly that the first real run happens after the push |
| `/gate` commits without consent | The skill's text requires an explicit accept; the reviewer checks this |

## Proof

1. **Hook blocks red checks:** in a throwaway git worktree with one deliberately failing assertion in `src/`, piping `{"stop_hook_active": false}` to the hook gives exit **2**, with `make check` failure text on stderr.
2. **Hook passes green and no-op turns:** a clean tree gives exit 0 without running checks; code changed and green gives exit 0.
3. **No loop:** with a failing tree, repeated stops give exit 2 at most 3 times, then exit 0 with a `systemMessage`.
4. **Settings valid:** `.claude/settings.json` parses, and the hook path is executable.
5. **CI lint:** `actionlint` on `.github/workflows/ci.yml` passes. The commands it runs are exactly the `make` targets, which pass locally (paste the output).
6. **`/gate` works:** use `/gate` to approve this very change. Project skills register at session start, so if it isn't available as `/gate` yet, follow `SKILL.md` step by step and say so.
7. **Unchanged SDK:** `make check` passes (853 tests since 003); no file under `src/` or `tests/` is changed.

## Phases

- [x] Code owner accepts intent, spec diff and plan (2026-12-09)
- [x] Build 1–3 (hook, settings, `/gate`); Proof 1–4
- [x] Build 4 (CI); Proof 5
- [x] Docs 5–8; Proof 7
- [x] `/gate` (Proof 6); code owner approves; commit (`310a210`)

## Departures from the plan

- **CI also runs `make quickstart` and `make example`** in the integration job, not only `make test-integration`. The README tells reviewers to run them, so CI proves they still work. The cost is a few seconds.
- **Hook redesigned after the first gate (Review log, G1–G3):**
  - **"Changed code" now means "changed during this turn".** A `UserPromptSubmit` hook (`stop-gate.sh turn-start`) stores a fingerprint (HEAD's tree under the code paths, the uncommitted diff and untracked files; see G9 below) in `.git/chai-stop-gate/<session>.start`. Stop compares against it, so a turn that commits broken code is caught. Leftover changes from earlier turns don't tax Q&A turns. Without a fingerprint it falls back to "anything uncommitted".
  - **Blocking is bounded, not one-shot:** up to 3 blocks per turn. The counter resets on a fresh stop (`stop_hook_active` false). After 3, the hook exits 0 with a `systemMessage` telling the user that `make check` still fails. Proof 3 ("no loop") now means "at most 3 blocks".
  - **Build files count as code too:** `pyproject.toml`, `uv.lock`, `Makefile`, `.python-version` and `docker-compose.yml`.
  - **The fingerprint hashes HEAD's *tree* under those paths, not HEAD's id** (second gate, G9), so a docs-only commit doesn't count as a code change. Git runs with `GIT_OPTIONAL_LOCKS=0`, so the hook never takes `index.lock` from the agent.
  - **Known limits, documented:** two sessions in one checkout share a working tree, so one session's edits can trip the other's hook (AGENTS.md: use a worktree each). A turn that starts without a prompt (e.g. a background re-invoke) reuses the last prompt's fingerprint. State files in `.git/chai-stop-gate/` are a few bytes per session and aren't cleaned up.
- **The hook doesn't depend on `jq`.** It finds `"stop_hook_active": true` with a `grep -E` on the raw JSON, so a machine without `jq` can't turn the loop guard off.
- **The hook command uses `"$CLAUDE_PROJECT_DIR"`**, so the script path resolves wherever the session's working directory is. The subfolder limitation is still documented, because Claude Code only reads `.claude/settings.json` from the project the session starts in.
- **`/gate` hardened after the first two gates (G4, G5, G10):** it refuses to run unless the working tree equals the staged change (no unstaged or untracked files), so the checks and the commit see the same code; an explicit default-deny (only an unambiguous "accept" commits); the staged tree is pinned with `git write-tree` and re-checked before committing; the Review-log text is shown in the accept question.
- **AGENTS.md "Active:" line** was updated to name phase 7's open items; the plan didn't list it.
- **Actions are pinned by commit SHA**, with the version in a comment: `actions/checkout` v7.0.1 and `astral-sh/setup-uv` v10.4.2. These were the latest tags from `git ls-remote` on 2026-12-09, and their `action.yml` inputs were read before use.

## Proof results (2026-12-09)

**Re-run after the hook redesign** (throwaway worktree, scripted sessions; each case is `turn-start`, then an action, then Stop):
- **A:** a no-change turn gives exit 0 in 0 s.
- **C:** a turn that breaks code gives exit 2 (1/3), exit 2 (2/3), exit 2 (3/3), then exit 0 with a `systemMessage` on stdout.
- **B:** the next turn, with that breakage left over, is Q&A only: exit 0 in 0 s.
- **F:** with no fingerprint and a dirty failing tree, the fallback gives exit 2.
- **D:** a turn that *commits* broken code (clean tree afterwards) gives exit 2.
- **E:** a lint-clean edit gives exit 0 after the check runs.
- **G:** a new untracked failing test gives exit 2.
- **H** (after G9): the tree is red from a committed change, and the next turn commits docs only: exit 0 in 0 s, no check. A–E re-run after G9 with the same results.
- **I:** a turn that changes `.python-version` runs the check (6 s; green, so exit 0).
- **On the final script** (after G9 and G14): the coordinator ran A, C, D, E, H and I, and the third gate's verifier independently ran A–E and H. B, F and G weren't re-run after G9; the fingerprint change doesn't affect them (B and F don't commit; G is untracked).

First version (superseded by the results above):

1. **The hook blocks red checks.** In a throwaway `git worktree` at HEAD, with `raise AssertionError("deliberate failure for Proof 1")` at the top of `query.estimate_tokens`, `{"stop_hook_active": false}` piped to the hook gives **exit 2** after 8 s. Stderr starts `Stop hook: \`make check\` fails…` and includes `8 failed, 845 passed`.
2. **The hook passes green and no-op turns.**
   - A clean tree gives exit 0 in under 1 s (no checks run).
   - A lint-clean docstring edit in `src/` gives exit 0 after 6 s (`make check` ran and passed).
   - Two earlier "green" inputs were in fact not lint-clean: an unformatted trailing comment and a 103-character line. The hook correctly blocked both, with the ruff error.
3. **No loop.** The Proof 1 failing tree with `"stop_hook_active": true` gives exit 0 in 0 s.
4. **Settings are valid.** `jq -e '.hooks.Stop[] | .hooks[] | select(.type == "command") | .command' .claude/settings.json` prints the command, and `test -x .claude/hooks/stop-gate.sh` succeeds.
5. **CI lint.** `actionlint` 1.7.12 (official Docker image `rhysd/actionlint`) on `.github/workflows/ci.yml` gives exit 0, with no findings. As a sanity check, a deliberately broken workflow gives exit 1 with two errors. Every command in the workflow passed locally:
   - `uv sync --locked`: `Checked 22 packages`.
   - `make lint`: `36 files already formatted`.
   - `make typecheck`: `Success: no issues found in 16 source files`.
   - `make test-unit`: `756 passed, 97 deselected`.
   - `make test-matrix`: `756 passed, 97 deselected`, four times.
   - `CHAI_REQUIRE_CLICKHOUSE=1 make test-integration`: `97 passed, 756 deselected`.
   - `make quickstart` and `make example` print their hits.
   - **Not yet proven: a real GitHub Actions run.** There is no remote, so the first run happens on the code owner's first push.
6. **`/gate`:** see the Review log below. Project skills register at session start, so in the session that wrote it, `SKILL.md` is followed step by step instead of being invoked as `/gate`.
7. **Unchanged SDK.** No file under `src/` or `tests/` changed (`git diff --stat HEAD -- src tests` is empty), and `make check` gives 853 passed.

## Review log

### 2026-12-09: first `/gate` run (verifier and reviewer, fresh context)

**Verifier: FAIL.** Proof 6 was unbacked (the gate itself, which is circular on a first run), and Proof 7's text said 763 instead of 853 (**fixed**). Proofs 1–5 and 7 were independently re-established; a real GitHub Actions run is unverifiable without a remote.

**Reviewer: 4 Important, 4 nits.** Not taken to the code owner as-is: every Important finding was in code the coordinator had just written, so the change went back to build.

| # | Severity | Finding | Disposition |
|---|---|---|---|
| G1 | Important | A turn that commits its own broken code was never checked (diff against HEAD) | **Fixed**: turn-start fingerprint (scenario D) |
| G2 | Important | The loop guard made the hook one-shot, so the AGENTS.md "won't let the turn end while it fails" was false | **Fixed**: bounded to 3 blocks per turn (scenario C); docs say so |
| G3 | Important | Leftover uncommitted changes re-triggered the check on Q&A turns, and the bug-fix red step met "fix the code, not the tests" | **Fixed**: per-turn detection (scenario B). The red step is now documented: finish the fix in the same turn |
| G4 | Important | `/gate` had no default-deny for answers other than "accept" | **Fixed** |
| G5 | Nit | The commit could include changes staged after the review, and the Review-log text was unseen by the owner | **Fixed**: `git write-tree` pin; the log text goes in the question |
| G6 | Nit | Proof 6 unexecuted | Resolved by this gate and the next |
| G7 | Nit | `push` plus `pull_request` runs CI twice for same-repo PR branches | **Accepted**: harmless for a single-contributor repo with no remote yet; revisit when pushing |
| G8 | Nit | Build files didn't count as code; a missing `make`/`uv` gives a misleading "fails" message | **Fixed** (build files added). The message is accepted: its tail shows `command not found`, and blocking is bounded |

### 2026-12-09: second `/gate` run

**Verifier: PASS.** It independently re-ran scenarios A–G in its own worktree, plus Proofs 4, 5 and 7.

**Reviewer: 2 Important, 4 nits.** Both Important findings were sent back to build again.

| # | Severity | Finding | Disposition |
|---|---|---|---|
| G9 | Important | The fingerprint included HEAD's id, so a docs-only commit (e.g. committing an accepted plan) counted as a code change. It ran `make check`, or blocked on an earlier red tree. | **Fixed**: hash `git ls-tree -r HEAD -- <paths>` instead (scenario H) |
| G10 | Important | The `/gate` `write-tree` pin covers the index, but the checks run on the working tree. A partly staged change could be committed under a "PASS" it never had. | **Fixed**: `/gate` refuses unless the working tree equals the staged change |
| G11 | Nit | Files row 1, the Risks row and Proof 3 still described the one-shot design | **Fixed** |
| G12 | Nit | Two sessions in one checkout can trip each other's hook | **Documented** in AGENTS.md (use a worktree each) |
| G13 | Nit | A turn without a prompt reuses a stale fingerprint | **Documented** under Departures |
| G14 | Nit | `.python-version`/`docker-compose.yml` didn't count; `index.lock` races; state files never cleaned up | **Fixed** (paths, `GIT_OPTIONAL_LOCKS=0`); cleanup accepted as negligible |

### 2026-12-09: third `/gate` run, accepted by the code owner

**Verifier: PASS.** It re-ran scenarios A–E and H on the final script, plus Proofs 4, 5 and 7. **Reviewer: 0 Important, 0 pre-existing, 2 nits.**

| # | Severity | Finding | Disposition |
|---|---|---|---|
| G15 | Nit | The Departures wording says the fingerprint uses "HEAD" instead of HEAD's tree | Accepted; **corrected** in the 001 phase 7 commit |
| G16 | Nit | Proof results don't state that A–I ran on the final script | Accepted; **note added** in the 001 phase 7 commit |
