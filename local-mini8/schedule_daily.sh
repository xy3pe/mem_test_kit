#!/usr/bin/env bash
set -euo pipefail

# Daily schedule helper for local-mini8 evaluation suite (Linux/macOS cron or macOS launchd).
# Read-only by default (`show-cron` / `show-launchd` / `status`); only modifies schedule when
# explicitly invoked with `install-cron`, `uninstall-cron`, `install-launchd`, or `uninstall-launchd`.

here=$(cd "$(dirname "$0")" && pwd)
if [[ -f "$here/local.env" ]]; then
  source "$here/local.env"
else
  source "$here/local.env.example"
fi

hour_raw="${DAILY_SCHEDULE_HOUR:-2}"
minute_raw="${DAILY_SCHEDULE_MINUTE:-0}"
if [[ ! "$hour_raw" =~ ^[0-9]+$ || ! "$minute_raw" =~ ^[0-9]+$ ]]; then
  echo "Invalid DAILY_SCHEDULE_HOUR/MINUTE (expected digits): ${hour_raw}:${minute_raw}" >&2
  exit 2
fi
hour=$((10#$hour_raw))
minute=$((10#$minute_raw))
if (( hour < 0 || hour > 23 || minute < 0 || minute > 59 )); then
  echo "DAILY_SCHEDULE_HOUR/MINUTE out of range (expected 00..23 / 00..59): ${hour_raw}:${minute_raw}" >&2
  exit 2
fi

log_dir="${DAILY_BENCH_ROOT:-/Volumes/data1/agent-memory-daily-bench}/logs"
label="com.openjiuwen.mem2.daily-eval"
plist_path="${HOME:-}/Library/LaunchAgents/${label}.plist"
cron_begin="# BEGIN MEM2_DAILY_SUITE"
cron_end="# END MEM2_DAILY_SUITE"
schedule_path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if [[ -n "${HOME:-}" ]]; then
  schedule_path="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
fi

cron_entry() {
  # Note: Do not emit CRON_TZ in crontab (unsupported on macOS/Debian Vixie cron and leaks
  # to subsequent cron entries on RHEL/cronie). Cron triggers in host system timezone;
  # TZ=Asia/Shanghai inside the command keeps report dates & log filenames in Asia/Shanghai.
  # Bootstrap redirection captures early errors before daily.sh switches to per-day logs.
  local bootstrap_log="${log_dir}/cron-bootstrap.log"
  printf '%d %d * * * env PATH=%q TZ=Asia/Shanghai DAILY_LOG_TO_FILE=true /bin/bash %q run >> %q 2>&1\n' \
    "$minute" "$hour" "$schedule_path" "${here}/daily.sh" "$bootstrap_log"
}

xml_escape() {
  local s=$1
  s=${s//&/\&amp;}
  s=${s//</\&lt;}
  s=${s//>/\&gt;}
  s=${s//\"/\&quot;}
  s=${s//\'/\&apos;}
  printf '%s' "$s"
}

render_plist() {
  local x_label x_here x_path x_log
  x_label=$(xml_escape "$label")
  x_here=$(xml_escape "$here")
  x_path=$(xml_escape "$schedule_path")
  x_log=$(xml_escape "$log_dir")
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${x_label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${x_here}/daily.sh</string>
    <string>run</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${x_here}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${x_path}</string>
    <key>TZ</key>
    <string>Asia/Shanghai</string>
    <key>DAILY_LOG_TO_FILE</key>
    <string>true</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>${hour}</integer>
    <key>Minute</key>
    <integer>${minute}</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>${x_log}/launchd-bootstrap.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${x_log}/launchd-bootstrap.stderr.log</string>
  <key>RunAtLoad</key>
  <false/>
</dict>
</plist>
EOF
}

_tmp_files=()
cleanup_tmp() {
  if (( ${#_tmp_files[@]} > 0 )); then
    rm -f "${_tmp_files[@]}"
  fi
}
trap cleanup_tmp EXIT

update_crontab() {
  local mode=$1
  local current clean
  current=$(mktemp)
  clean=$(mktemp)
  _tmp_files+=("$current" "$clean")
  crontab -l >"$current" 2>/dev/null || true
  awk -v b="$cron_begin" -v e="$cron_end" '$0==b{skip=1;next}$0==e{skip=0;next}!skip{print}' "$current" >"$clean"
  if [[ "$mode" == "install" ]]; then
    mkdir -p "$log_dir"
    {
      cat "$clean"
      echo "$cron_begin"
      cron_entry
      echo "$cron_end"
    } | crontab -
    echo "Installed daily cron entry (triggers daily at $(printf '%02d:%02d' "$hour" "$minute") host timezone $(date +%Z); per-day logs in ${log_dir}/daily-eval-YYYY-MM-DD.log)"
  else
    crontab "$clean"
    echo "Uninstalled daily cron entry (${cron_begin})"
  fi
}

require_darwin() {
  if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "launchd commands are only supported on macOS (use install-cron on Linux)." >&2
    exit 2
  fi
  if [[ -z "${HOME:-}" ]]; then
    echo "HOME must be set for launchd installation." >&2
    exit 2
  fi
}

case "${1:-show-cron}" in
  show-cron)
    cron_entry
    ;;
  install-cron)
    update_crontab install
    ;;
  uninstall-cron)
    update_crontab uninstall
    ;;
  show-launchd)
    render_plist
    ;;
  install-launchd)
    require_darwin
    mkdir -p "$log_dir" "$(dirname "$plist_path")"
    render_plist > "$plist_path"
    launchctl unload "$plist_path" >/dev/null 2>&1 || true
    launchctl load "$plist_path"
    echo "Installed and loaded ${plist_path} (runs daily at $(printf '%02d:%02d' "$hour" "$minute"))"
    ;;
  uninstall-launchd)
    require_darwin
    launchctl unload "$plist_path" >/dev/null 2>&1 || true
    rm -f "$plist_path"
    echo "Uninstalled ${plist_path}"
    ;;
  status)
    if [[ "$(uname -s)" == "Darwin" ]]; then
      echo "[launchd]"
      launchctl list | grep -F "$label" || echo "Not loaded in launchd (${label})"
    fi
    echo "[cron]"
    (crontab -l 2>/dev/null || true) | awk -v b="$cron_begin" -v e="$cron_end" '$0==b{show=1}show{print}$0==e{show=0}'
    ;;
  *)
    echo "Usage: bash local-mini8/schedule_daily.sh show-cron|install-cron|uninstall-cron|show-launchd|install-launchd|uninstall-launchd|status" >&2
    exit 2
    ;;
esac
