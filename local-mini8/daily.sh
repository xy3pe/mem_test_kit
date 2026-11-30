#!/usr/bin/env bash
set -euo pipefail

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

exec "$python_bin" -B "$here/daily_runner.py" "$@"
