#!/usr/bin/env bash
# Commit the two generated data files and push them to main, surviving a push
# that is rejected because main moved (a human push, or an overlapping run).
#
# On a rejection the remote tip is fetched, the two data files are re-applied on
# top of it and committed again. Nothing else is touched, and no rebase is
# needed, so it also works in a shallow (fetch-depth: 1) checkout.
#
# Usage: commit_data.sh "commit message" [branch]
set -euo pipefail

MESSAGE="${1:-chore: update MCD monitor data}"
BRANCH="${2:-main}"
FILES=(signal_status.json .mcd_signal_state.json)

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

stage() {
  local present=()
  for f in "${FILES[@]}"; do
    [ -f "$f" ] && present+=("$f")
  done
  [ "${#present[@]}" -gt 0 ] && git add -- "${present[@]}"
  return 0
}

stage
if git diff --cached --quiet; then
  echo "No data changes to commit."
  exit 0
fi
git commit -q -m "$MESSAGE"

for attempt in 1 2 3 4 5; do
  if git push origin "HEAD:${BRANCH}"; then
    echo "Pushed (attempt ${attempt})."
    exit 0
  fi
  echo "Push rejected (attempt ${attempt}); re-applying data on the new tip."

  keep="$(mktemp -d)"
  for f in "${FILES[@]}"; do
    [ -f "$f" ] && cp "$f" "$keep/"
  done

  git fetch --depth=1 origin "${BRANCH}"
  git reset -q --hard "origin/${BRANCH}"

  for f in "${FILES[@]}"; do
    [ -f "$keep/$f" ] && cp "$keep/$f" "$f"
  done
  rm -rf "$keep"

  stage
  if git diff --cached --quiet; then
    echo "Remote already holds identical data."
    exit 0
  fi
  git commit -q -m "$MESSAGE"
  sleep $((attempt * 2))
done

echo "Could not push after 5 attempts." >&2
exit 1
