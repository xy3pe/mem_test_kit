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
run_id = str(state.get("run_id", ""))
schedule = None
if run_id:
    database = result / "runtime" / "run_store.sqlite3"
    if database.is_file():
        try:
            schedule = RunStore(database).scheduler_snapshot(run_id)
        except Exception as exc:
            schedule = exc

print(
    f"status={state.get('status')} commit={str(state.get('commit', ''))[:8]} "
    f"workers={state.get('scheduler_max_workers')}"
)
print(f"result={result}")
if schedule is not None and not isinstance(schedule, Exception):
    print(
        f"scheduler state={schedule.state} terminal={str(schedule.terminal).lower()} "
        f"queued={schedule.queued} running={schedule.running} "
        f"succeeded={schedule.succeeded} failed={schedule.failed} "
        f"blocked={schedule.blocked} cancelled={schedule.cancelled} "
        f"max_workers={schedule.max_workers}"
    )
elif schedule is not None:
    print(f"scheduler unavailable: {schedule}")
else:
    print("scheduler unavailable: run_store_or_run_id_missing")

summary_path = result / "runtime" / "stage_summary.json"
if summary_path.exists():
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    valid = summary.get("valid", 0)
    target = len(summary.get("target_samples") or [])
    print(
        f"valid={valid}/{target} failed={len(summary.get('failed') or [])} "
        f"blocked={len(summary.get('blocked') or [])} "
        f"invalid={len(summary.get('invalid') or [])} "
        f"missing={len(summary.get('missing') or [])}"
    )
    replay_overall = summary.get("overall") or {}
    for cutoff in (10, 20, 50):
        correct = summary.get(f"correct_at_{cutoff}")
        accuracy = summary.get(f"accuracy_at_{cutoff}")
        if correct is None:
            replay_cutoff = replay_overall.get(f"Top{cutoff}") or {}
            correct = replay_cutoff.get("correct")
            accuracy = replay_cutoff.get("accuracy")
        if correct is not None and accuracy is not None:
            print(f"Top{cutoff}={correct}/{valid}={accuracy * 100:.2f}%")
    wall = summary.get("memory_retrieval_e2e_wall_ms") or {}
    if wall.get("count"):
        print(
            "memory_retrieval_e2e_wall_ms "
            + " ".join(
                f"{key}={wall[key]:.2f}"
                for key in ("avg", "p50", "p95", "p99", "min", "max")
                if isinstance(wall.get(key), (int, float))
            )
        )
    internal = summary.get("storage_recall_wall_ms") or {}
    if internal.get("count"):
        print(
            "storage_recall_wall_ms(diagnostic) "
            + " ".join(
                f"{key}={internal[key]:.2f}"
                for key in ("avg", "p50", "p95", "p99")
                if isinstance(internal.get(key), (int, float))
            )
        )
else:
    print("stage_summary=not_ready")
PY

result=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("result", ""))' "$STATE")
if [[ -n "$result" ]]; then
  workers=$(ps -u "$(id -un)" -o args= 2>/dev/null \
    | grep -F "$result" \
    | grep -Ec 'scheduler_worker.py|run_e2e_eval.py' || true)
  echo "active_sample_workers=$workers"
  if [[ -s "$result/runtime/finalizer.log" ]]; then
    echo "latest_scheduler=$(tail -n 1 "$result/runtime/finalizer.log")"
  elif [[ -s "$result/runtime/scheduler_status.json" ]]; then
    echo "scheduler_status=$result/runtime/scheduler_status.json"
  fi
fi
