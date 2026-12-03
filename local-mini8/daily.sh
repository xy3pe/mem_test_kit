#!/usr/bin/env bash
set -euo pipefail

# Ensure standard user/Homebrew binary directories are in PATH under cron/launchd.
_extra_paths=(/opt/homebrew/bin /usr/local/bin)
if [[ -n "${HOME:-}" ]]; then
  _extra_paths+=("${HOME}/.local/bin")
fi
for _p in "${_extra_paths[@]}"; do
  if [[ -d "$_p" && ":${PATH:-}:" != *":$_p:"* ]]; then
    PATH="$_p:${PATH:-}"
  fi
done
export PATH
export TZ="${TZ:-Asia/Shanghai}"

here=$(cd "$(dirname "$0")" && pwd)
if [[ -f "$here/local.env" ]]; then
  source "$here/local.env"
else
  source "$here/local.env.example"
fi

if [[ -x "${MINI8_WORK:-}/venv/bin/python" ]]; then
  python_bin="$MINI8_WORK/venv/bin/python"
else
  python_bin="${PYTHON_BIN:-python3}"
fi

# Default subcommand to `run` if no arguments provided.
if [[ $# -eq 0 ]]; then
  set -- run
fi

if [[ "${DAILY_LOG_TO_FILE:-false}" == "true" ]]; then
  log_dir="${DAILY_BENCH_ROOT:-/Volumes/data1/agent-memory-daily-bench}/logs"
  mkdir -p "$log_dir"
  log_file="$log_dir/daily-eval-$(date +%F).log"
  exec >>"$log_file" 2>&1
  echo "=== [$(date '+%F %T %Z')] daily.sh $* ==="
fi

if [[ "${1:-}" == "run" && "${DAILY_AUTO_UPDATE:-false}" == "true" ]]; then
  _skip_auto_update=false
  for _arg in "$@"; do
    if [[ "$_arg" == "--no-auto-update" ]]; then
      _skip_auto_update=true
      break
    fi
  done
  if [[ "$_skip_auto_update" == "false" ]]; then
    "$python_bin" -B "$here/daily_runner.py" update --allow-stale-non-sut
  fi
fi

exec "$python_bin" -B "$here/daily_runner.py" "$@"
