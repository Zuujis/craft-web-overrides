#!/usr/bin/env bash
# Publishes apps (tools/publish.py) and commits what changed to main. Apps publish at the same time, and all of them write
# manifest.json, so when another one's commit came first, this starts again from the new main.
#
#     tools/publish.sh <results dir> <app...>
#
# It throws away local changes in its checkout, so it only runs in a workflow.
set -euo pipefail
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "publish.sh runs only in a workflow: it resets the checkout" >&2; exit 1; }
cd "$(dirname "$0")/.."

# In a function, so bash has read all of it before the reset below can change this file.
publish() {
  local attempt errors=0
  git config user.name "craft-web-overrides"
  git config user.email "craft-web-overrides@users.noreply.github.com"
  for attempt in $(seq 1 20); do
    if ! git fetch -q origin main; then
      echo "Could not fetch main (attempt $attempt)"
      pause
      continue
    fi
    git reset -q --hard FETCH_HEAD
    # GitHub's API can fail for a moment. A real problem fails every time.
    if ! python3 -I tools/publish.py "$@"; then
      errors=$((errors + 1))
      [ "$errors" -lt 3 ] || break
      echo "Publishing failed (attempt $attempt); trying again"
      pause
      continue
    fi
    git add manifest.json STATUS.md tried.json failing.json
    if git diff --cached --quiet; then
      echo "Nothing changed"
      return 0
    fi
    git commit -q -m "Update manifest and status"
    if git push -q origin HEAD:main; then
      return 0
    fi
    echo "main moved or the push failed (attempt $attempt); starting again from the new main"
    pause
  done
  echo "Could not publish" >&2
  return 1
}

pause() {
  sleep "$((RANDOM % ${PUBLISH_WAIT:-10} + 1))"
}

publish "$@"
exit
