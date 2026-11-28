#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
source "$here/local.env.example"
run_dir="${1:-$DAILY_BENCH_ROOT/reports/$(TZ=Asia/Shanghai date +%F)-v41-mini8}"
"$MINI8_WORK/venv/bin/python" "$here/run.py" prepare "$run_dir"
exec "$MINI8_WORK/venv/bin/python" "$here/run.py" run "$run_dir"
