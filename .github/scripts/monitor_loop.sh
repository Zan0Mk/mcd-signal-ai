#!/usr/bin/env bash
# Run the MCD monitor repeatedly inside ONE workflow job.
#
# GitHub's "*/5" schedule is best-effort: runs are often late by 30+ minutes or
# skipped for hours, which leaves the dashboard STALE. Instead, each job loops
# for DURATION seconds and runs the monitor every INTERVAL seconds; the workflow
# then starts its own next run (workflow_dispatch), so the chain keeps going
# without depending on the schedule.
#
# INTERVAL defaults to 360 s (10 commits per hour): GitHub Pages has a soft limit
# of 10 builds per hour, and every commit here triggers one Pages build.
#
# Usage: monitor_loop.sh   (settings via MCD_LOOP_INTERVAL_SEC / MCD_LOOP_DURATION_SEC)
set -uo pipefail

INTERVAL="${MCD_LOOP_INTERVAL_SEC:-360}"
DURATION="${MCD_LOOP_DURATION_SEC:-3300}"
BRANCH="${MCD_BRANCH:-main}"

end=$((SECONDS + DURATION))
runs=0
ok=0

while :; do
  runs=$((runs + 1))
  started=$SECONDS
  echo "::group::Monitor run ${runs} ($(date -u +%H:%M:%SZ))"

  # Start every iteration from the newest commit: picks up code pushed by a
  # human and the data pushed by the previous iteration.
  if git fetch -q --depth=1 origin "${BRANCH}"; then
    git reset -q --hard "origin/${BRANCH}"
  else
    echo "fetch failed; continuing with the local copy"
  fi

  if python mcd_monitor.py && python validate_status.py signal_status.json; then
    if bash .github/scripts/commit_data.sh "chore: update MCD V3.2 monitor data"; then
      ok=$((ok + 1))
      python mcd_monitor.py --flush || echo "notification flush failed"
      bash .github/scripts/commit_data.sh "chore: update MCD notification queue" \
        || echo "notification queue commit failed"
    else
      echo "data commit failed"
    fi
  else
    echo "monitor or validation failed; nothing committed"
  fi
  echo "::endgroup::"

  next=$((started + INTERVAL))
  if [ "${next}" -ge "${end}" ]; then
    break
  fi
  wait_for=$((next - SECONDS))
  if [ "${wait_for}" -gt 0 ]; then
    sleep "${wait_for}"
  fi
done

echo "Finished: ${ok}/${runs} runs committed."
# Red job only when nothing at all succeeded, so real breakage stays visible.
[ "${ok}" -gt 0 ]
