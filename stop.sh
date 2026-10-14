#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || exit 2
# shellcheck disable=SC1090
source "$CONFIG"
STATE="$BASE/nightly/state.json"
[[ -f "$STATE" ]] || { echo "No active state."; exit 0; }
result=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("result", ""))' "$STATE")
[[ -n "$result" ]] || exit 0
pids=$(ps -u "$(id -un)" -o pid=,args= | awk -v r="$result" 'index($0,r){print $1}')
[[ -z "$pids" ]] || kill -TERM $pids 2>/dev/null || true
for f in "$result"/runtime/*.pid "$result"/shards/shard*/launcher*.pid; do
  [[ -s "$f" ]] && kill -TERM "$(tr -cd '0-9' <"$f")" 2>/dev/null || true
done
"$PYTHON_BIN" - "$STATE" <<'PY'
import json,sys
from datetime import datetime
from pathlib import Path
p=Path(sys.argv[1]); x=json.loads(p.read_text()); x["status"]="user_stopped"; x["updated_at"]=datetime.now().astimezone().isoformat(); p.write_text(json.dumps(x,indent=2)+"\n")
PY
echo "Stopped only the run recorded in $STATE"
