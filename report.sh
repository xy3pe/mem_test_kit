#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || exit 2
# shellcheck disable=SC1090
source "$CONFIG"
mkdir -p "$BASE/nightly"
report="$BASE/nightly/morning-report.txt"
{
  echo "Mem2 LongMemEval report $(TZ="${TIMEZONE:-Asia/Shanghai}" date --iso-8601=seconds)"
  "$ROOT/metrics.sh"
} | tee "$report"
echo "saved=$report"
