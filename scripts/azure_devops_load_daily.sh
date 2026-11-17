#!/bin/bash
# Runs the Azure DevOps proof-of-concept loader once each working day, at 17:05 Colombo, so that the day's time is in Azure DevOps before the 17:30 report
# (and the whole week before Friday's 17:45 report). The loader adds nothing twice, so running it again is harmless.
#
#   bash scripts/azure_devops_load_daily.sh          keep running: load once a working day from 17:05 (also if started later that day)
#   bash scripts/azure_devops_load_daily.sh --once   check once, load if it is due, and stop
#
# It does not approve or post anything. It only writes the dummy data into the proof-of-concept project.
# Remembers the last day it loaded in data/live/ado_loader.last (git-ignored).

cd "$(dirname "$0")/.." || exit 1
STATE="${ADO_LOADER_STATE:-data/live/ado_loader.last}"
mkdir -p "$(dirname "$STATE")"

due() {
  local day dow hhmm last
  day="$(TZ=Asia/Colombo date +%Y-%m-%d)"; dow="$(TZ=Asia/Colombo date +%u)"; hhmm="$(TZ=Asia/Colombo date +%H%M)"
  last="$(cat "$STATE" 2>/dev/null)"
  [ "$dow" -le 5 ] && (( 10#$hhmm >= 1705 )) && [ "$last" != "$day" ]
}

load_now() {
  local day; day="$(TZ=Asia/Colombo date +%Y-%m-%d)"
  echo "[$(date '+%a %d %b %H:%M')] loading the Azure DevOps proof-of-concept data"
  if env -u VIRTUAL_ENV uv run --frozen python scripts/azure_devops_load_plan.py --apply; then
    echo "$day" > "$STATE"; echo "[$(date '+%H:%M')] done for $day"; return 0
  fi
  echo "[$(date '+%H:%M')] the load FAILED; trying again in 10 minutes"; return 1
}

if [ "$1" = "--once" ]; then
  if due; then load_now; else echo "not due: nothing to load now"; fi
  exit 0
fi

echo "[$(date '+%a %d %b %H:%M')] Azure DevOps daily loader running: it loads once each working day from 17:05 Colombo"
while true; do
  if due; then load_now || { sleep 600; continue; }; fi
  sleep 60
done
