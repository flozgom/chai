# Intent 002: workflow controls (Stop hook, `/gate`, CI)

> **Status:** accepted by the code owner on 2026-12-09. Follows the review of v1
> ([plan 001, Review log](../plans/001-sdk-v1.md)). It was proposed to come before the bug fixes
> (`003-v1-review-fixes`); the code owner ran 003 first instead (committed as `13584ee`).

## Problem

The checks exist (`make check`, the verifier, the reviewer), but **nothing triggers them reliably**:

- **Verification is advisory.** `AGENTS.md` asks agents to run `make check` before saying "done", but nothing enforces it. In the playbook's words, a written rule "is a control, though an advisory one".
- **Each approval is assembled by hand.** Running the verifier and reviewer and summarising for the code owner was done ad hoc twice in one session, a little differently each time.
- **Work outside Claude Code isn't covered.** Human commits and other contributors aren't checked. The integration suite only runs when someone remembers to start Docker.

## Proposed outcome

1. **Stop hook.**
   - A Claude Code session that changed code can't end its turn while `make check` fails. It gets the failure output and keeps working.
   - Turns that don't touch code (Q&A, docs) pay nothing.
2. **`/gate` command.**
   - One command runs the verifier and reviewer subagents on the staged change and presents a single summary: evidence, ranked findings, blockers.
   - It asks the code owner "accept / changes" and commits **only** on accept.
3. **CI (GitHub Actions).**
   - On every push and pull request, run the same checks as `make check`, the 3.10–3.13 matrix, and the integration tests against a ClickHouse 25.8 service container.
   - CI calls the same `make` targets, so local and CI checks can't drift apart.

**Success:**
- A deliberately broken change can't be reported "done" by Claude.
- `/gate` produces the same summary shape every time.
- The workflow file passes lint and starts running on the first push.

## Affected users and systems

- Contributors using Claude Code in this repo: the hook and `/gate`.
- The code owner: `/gate` is where they approve.
- GitHub: only once the repo is pushed. **There's no remote yet.**
- Not affected: the SDK's runtime behaviour, its public API and its dependencies.

## Constraints

- No new runtime dependencies. The tooling stays out of the published package.
- **Hook:**
  - It must be fast (the check takes about 2 s today), skip when no code under `src/`, `tests/` or `examples/` changed, and never loop forever.
  - It only fires for sessions started at the repo root. That limit gets documented.
- **`/gate`:**
  - It must never commit without an explicit accept.
  - It must not modify code; the subagents only report.
- **CI:**
  - It needs no secrets. The evals workflow, which does need an API key, belongs to 003.
  - Creating the GitHub repo and pushing are the code owner's decision, including its visibility.

## Open questions

- Should the hook also require ClickHouse to be up? *Proposed: no.* It runs whatever `make check` runs, and if Docker is down the integration tests skip. CI is where integration is always enforced.
- Repo visibility and when to push: *the code owner decides, outside this change.*
