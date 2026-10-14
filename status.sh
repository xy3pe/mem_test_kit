#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || { echo "missing config; run ./mem2-lme setup" >&2; exit 2; }
# shellcheck disable=SC1090
source "$CONFIG"
STATE="$BASE/nightly/state.json"
[[ -f "$STATE" ]] || { echo "No run state yet: $STATE"; exit 0; }
"$PYTHON_BIN" - "$STATE" <<'PY'
import json, sys
from pathlib import Path
s=json.loads(Path(sys.argv[1]).read_text())
r=Path(s.get("result", ""))
summary=r/"runtime"/"stage_summary.json"
print(f"status={s.get('status')} commit={str(s.get('commit',''))[:8]} shards={s.get('num_shards')}")
print(f"result={r}")
if summary.exists():
    x=json.loads(summary.read_text())
    n=x.get("valid", 0)
    print(f"valid={n}/500 failed={len(x.get('failed') or [])} invalid={len(x.get('invalid') or [])} missing={len(x.get('missing') or [])}")
    replay_overall=x.get("overall") or {}
    for k in (10,20,50):
        c=x.get(f"correct_at_{k}")
        a=x.get(f"accuracy_at_{k}")
        if c is None:
            replay_cutoff=replay_overall.get(f"Top{k}") or {}
            c=replay_cutoff.get("correct")
            a=replay_cutoff.get("accuracy")
        if c is not None and a is not None:
            print(f"Top{k}={c}/{n}={a*100:.2f}%")
    w=x.get("memory_retrieval_e2e_wall_ms") or {}
    if w.get("count"):
        print("memory_retrieval_e2e_wall_ms " + " ".join(f"{k}={w[k]:.2f}" for k in ("avg","p50","p95","p99","min","max") if isinstance(w.get(k),(int,float))))
    internal=x.get("storage_recall_wall_ms") or {}
    if internal.get("count"):
        print("storage_recall_wall_ms(diagnostic) " + " ".join(f"{k}={internal[k]:.2f}" for k in ("avg","p50","p95","p99") if isinstance(internal.get(k),(int,float))))
else:
    print("stage_summary=not_ready")
PY

result=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("result", ""))' "$STATE")
if [[ -n "$result" ]]; then
  workers=$(ps -u "$(id -un)" -o args= 2>/dev/null | grep -F "$result" | grep -Ec 'run_e2e_eval.py|lme_fixed_context_replay.py --mode worker' || true)
  done_count=$(find "$result/shards" -name SHARD_DONE -type f 2>/dev/null | awk 'END {print NR}')
  echo "active_sample_workers=$workers shards_done=$done_count"
  if [[ -s "$result/runtime/recovery.log" ]]; then
    echo "latest_recovery=$(tail -n 1 "$result/runtime/recovery.log")"
  fi
fi
