---
name: gate
description: Approval gate for a change in this repo. Runs the verifier and reviewer subagents on the staged change in parallel, prints one summary (evidence, ranked findings, blockers), asks the code owner "accept / changes", and commits only on an explicit accept. Use when a change is built, staged and ready for the code owner's approval (AGENTS.md workflow, step 4).
---

# /gate: the code owner's approval step

The agent that wrote the change never approves it. This skill gathers the evidence and asks the
code owner. **It never edits code** and **never commits without an explicit "accept" given in
this run.** An accept from an earlier gate doesn't carry over.

## 1. Pin down the change

- `git diff --cached --stat`. If nothing is staged, show `git status --short`, say the gate
  reviews the staged diff only, and stop.
- The checks run on the working tree, so it must equal what gets committed: `git diff --quiet`
  (no unstaged changes to tracked files) and `git ls-files --others --exclude-standard` (no
  untracked files) must both come back empty. Otherwise list what isn't staged, say the gate
  needs the change fully staged (or stashed), and stop.
- Pin what is being reviewed: `git write-tree` prints the staged tree's id. Note it as `TREE`.
- The active plan: the one named in the arguments, otherwise the highest-numbered
  `docs/plans/NNN-*.md` with unchecked items. Note its `NNN-slug`.

## 2. Run both subagents in parallel, in one message

- `verifier`: "Verify change NNN-slug: the staged diff (`git diff --cached`) against the Proof
  section of docs/plans/NNN-slug.md. Report-only."
- `reviewer`: "Review the staged diff (`git diff --cached`) of change NNN-slug against REVIEW.md,
  the specs it touches and docs/plans/NNN-slug.md. Report-only."

Run them in the foreground: the summary needs both results.

## 3. Print the summary, always in this shape

```
## Gate: NNN-slug (<staged files> files, +<added>/-<removed>)

Verification: PASS | FAIL (verifier)
  make check        → <literal tail>
  make test-matrix  → <literal tail, or "not run: <reason>">
  examples          → <ok / traceback / not run: reason>

Review: <N> Important, <M> pre-existing, <K> nits (reviewer)
| # | Severity | file:line | Finding | Failure scenario |
|---|----------|-----------|---------|------------------|
| … most severe first … |

Blockers: <verifier FAIL and every Important finding, or "none">
```

Quote evidence literally; never paraphrase a failing tail into "mostly passes".

## 4. Ask the code owner

Use AskUserQuestion with two options: **accept** (commit the staged change as is) and
**changes** (don't commit). If there are blockers, say in the question that accepting overrides
them, and that the override will be recorded. Put the Review-log entries you would write on
accept (one line per finding: number, disposition, reason) in the question, so the code owner
sees exactly what gets recorded.

**Default deny.** Only an unambiguous "accept" commits. Anything else means *do not commit*:
"changes", free text (even "accept, but also fix X"), a declined or unanswered question, or a
run with nobody to ask.

## 5. Act on the answer

- **changes**: commit nothing. List what the code owner wants changed; the work goes back to
  the build step, and the next gate is a new run.
- **accept**:
  1. `git write-tree` must still print `TREE`. If it doesn't, the staged change moved after the
     review: commit nothing and say so.
  2. Write the Review-log entries shown in the question (and any blocker override) into the
     active plan, then `git add` that plan. That is the only file this skill may edit.
  3. Commit the staged change. Message: an imperative subject; a short body describing the
     change; then `Gate: verifier <PASS/FAIL>; reviewer <N> Important / <M> pre-existing /
     <K> nits; accepted by the code owner`; then the `make check` tail line; then the commit
     attribution trailer the session requires.
  4. Never push.
