#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || { echo "missing config; run ./mem2-lme setup" >&2; exit 2; }
# shellcheck disable=SC1090
source "$CONFIG"
STATE="$BASE/nightly/state.json"
[[ -f "$STATE" ]] || { echo "No run state yet: $STATE"; exit 0; }
export PYTHONPATH="$ROOT/template${PYTHONPATH:+:$PYTHONPATH}"

"$PYTHON_BIN" - "$STATE" <<'PY'
import json
import sys
from pathlib import Path

from evaluation.storage.run_store import RunStore

state = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
result = Path(state.get("result", ""))
summary_path = result / "runtime" / "stage_summary.json"
print("=== Mem2 LongMemEval main metrics ===")
print(
    f"status={state.get('status')} commit={str(state.get('commit', ''))[:8]} "
    f"workers={state.get('scheduler_max_workers')}"
)
print(f"result={result}")
run_id = str(state.get("run_id", ""))
database = result / "runtime" / "run_store.sqlite3"
if run_id and database.is_file():
    schedule = RunStore(database).scheduler_snapshot(run_id)
    print(
        f"scheduler state={schedule.state} terminal={str(schedule.terminal).lower()} "
        f"queued={schedule.queued} running={schedule.running} "
        f"succeeded={schedule.succeeded} failed={schedule.failed} "
        f"blocked={schedule.blocked} cancelled={schedule.cancelled} "
        f"max_workers={schedule.max_workers}"
    )
else:
    print("scheduler=unavailable")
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
if [[ -n "$result" ]]; then
  workers=$(ps -u "$(id -un)" -o args= 2>/dev/null | grep -F "$result" | grep -Ec 'run_e2e_eval.py|lme_fixed_context_replay.py --mode worker' || true)
  echo "active_sample_workers=$workers"
fi

print_llm_metrics() {
  local port=$1 token=$2 saved=$3 payload=
  payload=$(curl -fsS --max-time 3 -H "Authorization: Bearer $token" \
    "http://127.0.0.1:${port}/metrics" 2>/dev/null || true)
  if [[ -z "$payload" && -s "$saved" ]]; then
    payload=$(<"$saved")
  fi
  [[ -n "$payload" ]] || return 0
  "$PYTHON_BIN" - "$payload" <<'PY'
import json
import sys

try:
    payload = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit(0)
concurrency = payload.get("concurrency") or {}
key_pool = payload.get("key_pool") or {}
rotation = payload.get("rotation") or {}
print(
    f"llm_gateway requests={int(payload.get('requests') or 0)} "
    f"upstream={int(payload.get('upstream_requests') or 0)} "
    f"errors={int(payload.get('errors') or 0)} "
    f"active={int(concurrency.get('active') or 0)} "
    f"queued={int(concurrency.get('queued') or 0)} "
    f"capacity={int(concurrency.get('limit') or 0)} "
    f"keys_active={int(key_pool.get('active') or 0)} "
    f"keys_cooling={int(key_pool.get('cooling') or 0)} "
    f"keys_quota={int(key_pool.get('quota_exceeded') or 0)} "
    f"rate_rotations={int(rotation.get('rate_limit') or 0)} "
    f"quota_rotations={int(rotation.get('quota') or 0)}"
)
PY
}

print_embedding_metrics() {
  local saved=$1 payload=
  payload=$(curl -fsS --max-time 3 -H "Authorization: Bearer mem2-local" \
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
concurrency = x.get("concurrency") or {}
key_pool = x.get("key_pool") or {}
rotation = x.get("rotation") or {}
print(
    f"embedding_gateway requests={int(x.get('requests') or 0)} "
    f"upstream={int(x.get('upstream_requests') or 0)} "
    f"errors={int(x.get('errors') or 0)} "
    f"active={int(concurrency.get('active') or 0)} "
    f"queued={int(concurrency.get('queued') or 0)} "
    f"capacity={int(concurrency.get('limit') or 0)} "
    f"keys_active={int(key_pool.get('active') or 0)} "
    f"keys_cooling={int(key_pool.get('cooling') or 0)} "
    f"rate_rotations={int(rotation.get('rate_limit') or 0)}"
)
PY
}

if [[ -n "$result" ]]; then
  print_llm_metrics "$QA_CHAT_PORT" mem2-qa \
    "$result/runtime/llm_gateway_metrics.json"
  print_embedding_metrics "$result/runtime/embedding_gateway_metrics.json"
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
