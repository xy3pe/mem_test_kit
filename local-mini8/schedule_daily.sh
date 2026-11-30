#!/usr/bin/env bash
set -euo pipefail

# Daily schedule helper for local-mini8 evaluation suite (cron or macOS launchd).
# Read-only by default (`show-cron` / `show-launchd`); only modifies schedule when
# explicitly invoked with `install-launchd` or `uninstall-launchd`.

here=$(cd "$(dirname "$0")" && pwd)
if [[ -f "$here/local.env" ]]; then
  source "$here/local.env"
else
  source "$here/local.env.example"
fi

hour="${DAILY_SCHEDULE_HOUR:-2}"
minute="${DAILY_SCHEDULE_MINUTE:-0}"
log_dir="${DAILY_BENCH_ROOT:-/Volumes/data1/agent-memory-daily-bench}/logs"
label="com.openjiuwen.mem2.daily-eval"
plist_path="$HOME/Library/LaunchAgents/${label}.plist"

render_plist() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${here}/daily.sh</string>
    <string>run</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${here}</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>${hour}</integer>
    <key>Minute</key>
    <integer>${minute}</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>${log_dir}/daily-eval.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${log_dir}/daily-eval.stderr.log</string>
  <key>RunAtLoad</key>
  <false/>
</dict>
</plist>
EOF
}

case "${1:-show-cron}" in
  show-cron)
    echo "${minute} ${hour} * * * TZ=Asia/Shanghai /bin/bash \"${here}/daily.sh\" run >> \"${log_dir}/daily-eval-\$(date +\\%F).log\" 2>&1"
    ;;
  show-launchd)
    render_plist
    ;;
  install-launchd)
    mkdir -p "$log_dir" "$(dirname "$plist_path")"
    render_plist > "$plist_path"
    launchctl unload "$plist_path" >/dev/null 2>&1 || true
    launchctl load "$plist_path"
    echo "Installed and loaded ${plist_path} (runs daily at $(printf '%02d:%02d' "$hour" "$minute"))"
    ;;
  uninstall-launchd)
    launchctl unload "$plist_path" >/dev/null 2>&1 || true
    rm -f "$plist_path"
    echo "Uninstalled ${plist_path}"
    ;;
  status)
    launchctl list | grep -F "$label" || echo "Not loaded in launchd (${label})"
    ;;
  *)
    echo "Usage: bash local-mini8/schedule_daily.sh show-cron|show-launchd|install-launchd|uninstall-launchd|status" >&2
    exit 2
    ;;
esac
