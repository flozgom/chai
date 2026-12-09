#!/usr/bin/env bash
# Workflow-control hook (docs/plans/002-workflow-controls.md).
#
#   stop-gate.sh turn-start   UserPromptSubmit: fingerprint the code as the turn begins.
#   stop-gate.sh              Stop: if this turn changed the code (edits, new files or commits),
#                             the turn can't end while `make check` fails. Exit 2 blocks the stop
#                             and feeds stderr back to Claude, at most MAX_BLOCKS times in a row;
#                             then it lets the turn end, so it can never loop forever.
set -uo pipefail

MAX_BLOCKS=3
PATHS=(src tests examples pyproject.toml uv.lock Makefile .python-version docker-compose.yml)
export GIT_OPTIONAL_LOCKS=0  # never race the agent's own git add/commit for index.lock

input=$(cat)
cd "${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}" 2>/dev/null || exit 0
git_dir=$(git rev-parse --absolute-git-dir 2>/dev/null) || exit 0  # not a git repo: nothing to gate

session=$(printf '%s' "$input" | grep -Eo '"session_id"[[:space:]]*:[[:space:]]*"[^"]*"' | head -n 1 \
  | sed -E 's/.*"([^"]*)"$/\1/' | tr -cd 'A-Za-z0-9_-')
state="$git_dir/chai-stop-gate/${session:-default}"
mkdir -p "${state%/*}"

# Hash of the committed code (HEAD's tree under PATHS, so a docs-only commit doesn't count),
# the uncommitted diff and untracked files under PATHS: changes exactly when code changes.
fingerprint() {
  {
    git ls-tree -r HEAD -- "${PATHS[@]}" 2>/dev/null
    git diff HEAD -- "${PATHS[@]}" 2>/dev/null
    while IFS= read -r -d '' f; do
      printf '%s ' "$f"
      git hash-object -- "$f"
    done < <(git ls-files -z --others --exclude-standard -- "${PATHS[@]}")
  } | git hash-object --stdin
}

if [ "${1:-}" = "turn-start" ]; then
  fingerprint >"$state.start"
  exit 0
fi

# A fresh stop attempt (not a continuation after this hook blocked) resets the block counter.
if ! printf '%s' "$input" | grep -Eq '"stop_hook_active"[[:space:]]*:[[:space:]]*true'; then
  echo 0 >"$state.blocks"
fi
blocks=$(cat "$state.blocks" 2>/dev/null || echo 0)

# Did this turn change code? Compare with the turn-start fingerprint. Without one (the hooks were
# installed mid-session), fall back to "anything uncommitted".
if [ -s "$state.start" ]; then
  [ "$(fingerprint)" = "$(cat "$state.start")" ] && exit 0
elif git diff --quiet HEAD -- "${PATHS[@]}" \
  && [ -z "$(git ls-files --others --exclude-standard -- "${PATHS[@]}")" ]; then
  exit 0
fi

if out=$(make check 2>&1); then
  echo 0 >"$state.blocks"
  exit 0
fi

if [ "$blocks" -ge "$MAX_BLOCKS" ]; then
  printf '{"systemMessage": "Stop hook: make check still fails after %s blocked attempts in this turn; letting the turn end. Run make check before relying on this change."}\n' "$MAX_BLOCKS"
  exit 0
fi
echo $((blocks + 1)) >"$state.blocks"

{
  echo "Stop hook ($((blocks + 1))/$MAX_BLOCKS): \`make check\` fails after this turn changed the code, so the turn can't end yet. Fix the code, not the tests (AGENTS.md). If the failure is the deliberately failing test of a bug fix, finish the fix in this turn. Last 40 lines:"
  printf '%s\n' "$out" | tail -n 40
} >&2
exit 2
