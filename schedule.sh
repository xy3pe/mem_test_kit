#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || { echo "missing config" >&2; exit 2; }
# shellcheck disable=SC1090
source "$CONFIG"
action=${1:-show}
shift || true
start_time=${NIGHTLY_START_TIME:-23:00}
report_time=${MORNING_REPORT_TIME:-07:00}
workers=${SCHEDULER_MAX_WORKERS:-32}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --start) start_time=$2; shift 2 ;;
    --report) report_time=$2; shift 2 ;;
    --workers) workers=$2; shift 2 ;;
    *)
      echo "usage: ./mem2-lme schedule install [--start HH:MM] [--report HH:MM] [--workers N]" >&2
      exit 2
      ;;
  esac
done

for time_value in "$start_time" "$report_time"; do
  [[ "$time_value" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || {
    echo "invalid time: $time_value (expected HH:MM)" >&2
    exit 2
  }
done
[[ "$workers" =~ ^[0-9]+$ ]] && (( workers >= 1 && workers <= 32 )) || {
  echo "invalid worker count: $workers" >&2
  exit 2
}

start_hour=${start_time%:*}
start_minute=${start_time#*:}
report_hour=${report_time%:*}
report_minute=${report_time#*:}
# Strip leading zeroes so cron receives simple decimal fields.
start_hour=$((10#$start_hour))
start_minute=$((10#$start_minute))
report_hour=$((10#$report_hour))
report_minute=$((10#$report_minute))
begin='# BEGIN MEM2_LME_NIGHTLY_KIT'
end='# END MEM2_LME_NIGHTLY_KIT'
current=$(mktemp)
clean=$(mktemp)
trap 'rm -f "$current" "$clean"' EXIT
crontab -l >"$current" 2>/dev/null || true
awk -v b="$begin" -v e="$end" '$0==b{skip=1;next}$0==e{skip=0;next}!skip{print}' "$current" >"$clean"
case "$action" in
  install)
    {
      cat "$clean"
      echo "$begin"
      echo "CRON_TZ=$TIMEZONE"
      echo "$start_minute $start_hour * * * cd $(printf '%q' "$ROOT") && ./mem2-lme start --workers $workers --label nightly >> $(printf '%q' "$BASE/nightly/cron-start.log") 2>&1"
      echo "$report_minute $report_hour * * * cd $(printf '%q' "$ROOT") && ./mem2-lme report >> $(printf '%q' "$BASE/nightly/cron-report.log") 2>&1"
      echo "$end"
    } | crontab -
    echo "Installed daily run=$start_time report=$report_time workers=$workers timezone=$TIMEZONE."
    ;;
  remove)
    crontab "$clean"
    echo "Removed this kit's cron entries."
    ;;
  show)
    sed -n "/^$begin$/,/^$end$/p" "$current"
    ;;
  *) echo "usage: ./mem2-lme schedule install|remove|show" >&2; exit 2 ;;
esac
