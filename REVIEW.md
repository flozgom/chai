# REVIEW.md

The review policy for every change. The `reviewer` subagent follows it, and so do humans.
**Findings inform; they don't approve or block.** The code owner approves. The agent that
wrote the code has no way to approve it.

**Inputs:**
- The diff: `git diff <base>..HEAD`, or the staged or working-tree changes.
- The living specs in `docs/specs/` that the change touches, and the active `docs/plans/NNN-*.md`.
- `AGENTS.md`.

## Three passes

1. **Bugs and correctness.**
   - Logic errors, and edge cases the spec names but the code misses.
   - Error paths: only `ChaiError` subclasses may escape, and the original stays as `__cause__`.
   - Python 3.10 compatibility.
   - Assumptions about what the driver or server returns that no integration test backs. The fake transport only knows what we believe.
2. **Security.**
   - Values interpolated into SQL instead of bound as `{name:Type}`.
   - Identifiers that don't go through `_sql`.
   - The `readonly` default weakened.
   - Credentials or secrets in the diff.
   - Sensitive data in logs or exception messages.
3. **Compliance.**
   - Against `docs/specs/*`: behaviour and defaults. If behaviour changed, the spec must change in the same commit.
   - Against the plan: files, Proof, and departures recorded *in the same commit*.
   - Against the `AGENTS.md` invariants: no silent decisions, JSON-only results, one runtime dependency, `__all__` kept in sync.
   - README claims still true.
   - **Tests edited to make a fix pass.**

## Severity

- **Important:** a bug the change introduces or worsens, a security issue, a spec or invariant violation, or a README claim that is now false.
- **Pre-existing:** a real bug the change didn't introduce. Report it, but don't block on it.
- **Nit:** minor. **Report at most five nits per review.**

## Do not report

- Formatting and import order. Ruff owns those.
- `uv.lock` contents.
- Wording in `docs/AI_WORKFLOW.md`.
- Data values in `examples/sample_data.py`.
- Test parametrization style.
- Anything already listed as a deliberate omission in the README.
- A flagged concern in `docs/specs/architecture.md` that already has a decision.

## Output

One entry per finding, Important first:
- severity;
- `file:line`;
- the claim;
- a **concrete failure scenario** (inputs → wrong output or crash);
- a one-line fix.

End with `Verdict: N Important, M pre-existing, K nits`. Never write "approved".

**Dismissals:** when the code owner dismisses a finding, record the reason under
"Review log" in the active `docs/plans/NNN-*.md`, so it doesn't come back in the next review.
