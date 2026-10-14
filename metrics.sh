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
import json
import sys
from pathlib import Path

state = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
result = Path(state.get("result", ""))
summary_path = result / "runtime" / "stage_summary.json"
print("=== Mem2 LongMemEval main metrics ===")
print(
    f"status={state.get('status')} commit={str(state.get('commit', ''))[:8]} "
    f"shards={state.get('num_shards')}"
)
print(f"result={result}")
if not summary_path.exists():
    print("stage_summary=not_ready")
    raise SystemExit(0)

x = json.loads(summary_path.read_text(encoding="utf-8"))
n = int(x.get("valid") or 0)
replay_overall = x.get("overall") or {}
print(
    f"valid={n}/500 failed={len(x.get('failed') or [])} "
    f"invalid={len(x.get('invalid') or [])} missing={len(x.get('missing') or [])}"
)
for cutoff in (10, 20, 50):
    correct = x.get(f"correct_at_{cutoff}")
    accuracy = x.get(f"accuracy_at_{cutoff}")
    if correct is None:
        replay_cutoff = replay_overall.get(f"Top{cutoff}") or {}
        correct = replay_cutoff.get("correct")
        accuracy = replay_cutoff.get("accuracy")
    if correct is not None and isinstance(accuracy, (int, float)):
        print(f"Top{cutoff}={correct}/{n}={accuracy * 100:.2f}%")

by_type = x.get("by_question_type") or {}
if by_type:
    print("Top50_by_question_type:")
    for name, values in sorted(by_type.items()):
        valid = int(values.get("valid") or 0)
        correct = values.get("correct_at_50")
        accuracy = values.get("accuracy_at_50")
        if correct is None:
            replay_cutoff = values.get("Top50") or {}
            valid = int(replay_cutoff.get("total") or 0)
            correct = replay_cutoff.get("correct")
            accuracy = replay_cutoff.get("accuracy")
        if correct is not None and isinstance(accuracy, (int, float)):
            print(f"  {name}: {correct}/{valid}={accuracy * 100:.2f}%")

for key, label in (
    ("memory_retrieval_e2e_wall_ms", "memory_retrieval_e2e_wall_ms(primary)"),
    ("storage_recall_wall_ms", "storage_recall_wall_ms(diagnostic)"),
):
    values = x.get(key) or {}
    if values.get("count"):
        fields = " ".join(
            f"{field}={values[field]:.2f}"
            for field in ("avg", "p50", "p95", "p99", "min", "max")
            if isinstance(values.get(field), (int, float))
        )
        print(f"{label} count={values['count']} {fields}")

memory_units = x.get("persisted_memory_units_per_sample") or {}
if memory_units.get("count"):
    print(
        "persisted_memory_units "
        f"samples={memory_units['count']} total={memory_units.get('total')} "
        f"avg_per_sample={memory_units.get('avg', 0):.2f} "
        f"min={memory_units.get('min', 0):.0f} max={memory_units.get('max', 0):.0f}"
    )

complete = (result / "EXPERIMENT_COMPLETE").exists()
method_complete = any(
    (result / marker).exists()
    for marker in (
        "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE",
        "LONGMEMEVAL_FIXED_CONTEXT_REPLAY_COMPLETE",
    )
)
failed = (result / "EXPERIMENT_FAILED").exists()
print(
    "gate="
    + ("PASS" if complete and method_complete and not failed else "NOT_FINAL")
    + f" experiment_complete={complete} method_complete={method_complete} "
    + f"experiment_failed={failed}"
)
PY

result=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("result", ""))' "$STATE")
num_shards=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("num_shards", 0))' "$STATE")
if [[ -n "$result" ]]; then
  workers=$(ps -u "$(id -un)" -o args= 2>/dev/null | grep -F "$result" | grep -Ec 'run_e2e_eval.py|lme_fixed_context_replay.py --mode worker' || true)
  done_count=$(find "$result/shards" -name SHARD_DONE -type f 2>/dev/null | awk 'END {print NR}')
  echo "active_sample_workers=$workers shards_done=$done_count/$num_shards"
fi

print_chat_metrics() {
  local label=$1 port=$2 token=$3 saved=$4 payload=
  payload=$(curl -fsS --max-time 3 -H "Authorization: Bearer $token" \
    "http://127.0.0.1:${port}/metrics" 2>/dev/null || true)
  if [[ -z "$payload" && -s "$saved" ]]; then
    payload=$(<"$saved")
  fi
  [[ -n "$payload" ]] || return 0
  "$PYTHON_BIN" - "$label" "$payload" <<'PY'
import json
import sys

label = sys.argv[1]
try:
    payload = json.loads(sys.argv[2])
except json.JSONDecodeError:
    raise SystemExit(0)
total = payload.get("total") or {}
operational = payload.get("operational") or {}
print(
    f"{label}_api requests={int(total.get('requests') or 0)} "
    f"errors={int(total.get('errors') or 0)} "
    f"retries={int(operational.get('transient_retries') or 0)} "
    f"exhausted={int(operational.get('transient_exhausted') or 0)}"
)
PY
}

print_bge_metrics() {
  local saved=$1 payload=
  payload=$(curl -fsS --max-time 3 \
    "http://127.0.0.1:${BGE_PORT}/metrics" 2>/dev/null || true)
  if [[ -z "$payload" && -s "$saved" ]]; then
    payload=$(<"$saved")
  fi
  [[ -n "$payload" ]] || return 0
  "$PYTHON_BIN" - "$payload" <<'PY'
import json
import sys

try:
    x = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit(0)
print(
    f"bge_api requests={int(x.get('requests') or 0)} "
    f"successes={int(x.get('successes') or 0)} "
    f"failures={int(x.get('failures') or 0)} "
    f"429={int(x.get('upstream_429') or 0)} "
    f"20015={int(x.get('upstream_20015') or 0)} "
    f"81011={int(x.get('upstream_81011') or 0)}"
)
PY
}

if [[ -n "$result" ]]; then
  print_chat_metrics extract "$EXTRACT_CHAT_PORT" mem2-extract \
    "$result/runtime/extract_chat_metrics.json"
  print_chat_metrics qa "$QA_CHAT_PORT" mem2-qa \
    "$result/runtime/answer_judge_chat_metrics.json"
  print_bge_metrics "$result/runtime/cloud_bge_metrics.json"
  if [[ -s "$result/runtime/gitcode_publish_status.json" ]]; then
    "$PYTHON_BIN" - "$result/runtime/gitcode_publish_status.json" <<'PY'
import json, sys
x = json.load(open(sys.argv[1]))
print(f"gitcode_publish={x.get('status')} path={x.get('path')} commit={str(x.get('commit', ''))[:12]}")
PY
  elif [[ -e "$result/runtime/GITCODE_PUBLISH_FAILED" ]]; then
    echo "gitcode_publish=FAILED retry='./mem2-lme publish'"
  elif [[ "${AUTO_PUBLISH_RESULTS:-0}" == 1 ]]; then
    echo "gitcode_publish=pending"
  else
    echo "gitcode_publish=disabled"
  fi
fi
