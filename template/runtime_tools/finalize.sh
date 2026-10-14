#!/usr/bin/env bash
set -uo pipefail

[[ $# -eq 1 ]] || exit 2
NUM_SHARDS=$1
TOOLS=$(cd "$(dirname "$0")" && pwd)
# shellcheck disable=SC1091
source "$TOOLS/run.env"
DATA="$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json"
SAMPLES="$TOOLS/samples_full.txt"

echo $$ >"$EXP/runtime/finalizer.pid"
cleanup_finalizer() {
  if [[ ! -e "$EXP/EXPERIMENT_COMPLETE" ]]; then
    touch "$EXP/EXPERIMENT_FAILED"
    "$PY" "$TOOLS/update_state.py" "$STATE" failed "$COMMIT" "$REPO" "$EXP" "$NUM_SHARDS" 2>/dev/null || true
  fi
  for file in "$EXP/runtime/qa_chat_proxy.pid" "$EXP/runtime/extract_chat_proxy.pid" "$EXP/runtime/cloud_bge.pid" "$EXP/runtime/redis.pid"; do
    [[ -f "$file" ]] && kill -TERM "$(cat "$file")" 2>/dev/null || true
  done
}
trap cleanup_finalizer EXIT

while true; do
  done_count=$(find "$EXP/shards" -mindepth 2 -maxdepth 2 -name SHARD_DONE -type f 2>/dev/null | wc -l)
  "$PY" "$TOOLS/summarize.py" "$EXP" "$DATA" "$SAMPLES" >"$EXP/runtime/stage_summary.log" 2>&1 || true
  printf '%s shards_done=%s/%s\n' "$(date --iso-8601=seconds)" "$done_count" "$NUM_SHARDS" >>"$EXP/runtime/finalizer.log"
  if [[ "$done_count" -eq "$NUM_SHARDS" ]]; then
    break
  fi
  sleep 60
done

"$PY" "$TOOLS/summarize.py" "$EXP" "$DATA" "$SAMPLES" >"$EXP/runtime/initial_summary.log" 2>&1

for round in $(seq 1 "$RECOVERY_ROUNDS"); do
  mapfile -t targets < <("$PY" - "$EXP/runtime/stage_summary.json" <<'PY'
import json
import sys
from pathlib import Path

x = json.loads(Path(sys.argv[1]).read_text())
targets = set(x.get("failed") or []) | set(x.get("missing") or [])
targets |= {int(item["sample"]) for item in (x.get("invalid") or []) if "sample" in item}
for sample in sorted(targets):
    print(sample)
PY
  )
  [[ ${#targets[@]} -gt 0 ]] || break

  printf '%s recovery_round=%s targets=%s\n' \
    "$(date --iso-8601=seconds)" "$round" "${targets[*]}" >>"$EXP/runtime/recovery.log"
  declare -A affected=()
  for sample in "${targets[@]}"; do
    shard=$((sample % NUM_SHARDS))
    affected[$shard]=1
    tag=$(printf '%03d' "$sample")
    sample_out="$EXP/shards/shard${shard}/samples/s${tag}"
    mkdir -p "$sample_out"
    rm -f "$sample_out/COMPLETE" "$sample_out/FAILED" \
      "$sample_out/result.json" "$sample_out/canonical_attempt.txt"
  done

  recovery_pids=()
  for shard in "${!affected[@]}"; do
    rm -f "$EXP/shards/shard${shard}/SHARD_DONE" "$EXP/shards/shard${shard}/finished_at.txt"
    RECOVERY_ATTEMPT_OFFSET=$((round * SAMPLE_ATTEMPTS)) \
      "$TOOLS/run_shard.sh" "$shard" "$NUM_SHARDS" \
      >"$EXP/shards/shard${shard}/recovery_round${round}.log" 2>&1 &
    recovery_pids+=("$!")
  done
  for pid in "${recovery_pids[@]}"; do
    wait "$pid" || true
  done
  "$PY" "$TOOLS/summarize.py" "$EXP" "$DATA" "$SAMPLES" \
    >"$EXP/runtime/recovery_round${round}_summary.log" 2>&1 || true
  cp "$EXP/runtime/stage_summary.json" "$EXP/runtime/recovery_round${round}_summary.json"
  unset affected
done

"$PY" "$TOOLS/summarize.py" "$EXP" "$DATA" "$SAMPLES" >"$EXP/runtime/final_summary.log" 2>&1
"$PY" - "$EXP/runtime/stage_summary.json" "$EXP" "$NUM_SHARDS" <<'PY'
import json
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text())
exp = Path(sys.argv[2])
expected_shards = int(sys.argv[3])
retrieval_e2e = payload.get("memory_retrieval_e2e_wall_ms") or {}
storage_recall = payload.get("storage_recall_wall_ms") or {}
shards_done = len(list(exp.glob("shards/shard*/SHARD_DONE")))
ok = (
    payload.get("valid") == 500
    and not payload.get("failed")
    and not payload.get("invalid")
    and not payload.get("missing")
    and shards_done == expected_shards
    and retrieval_e2e.get("count") == 500
    and storage_recall.get("count") == 500
    and all(
        isinstance(retrieval_e2e.get(key), (int, float))
        and retrieval_e2e[key] > 0
        for key in ("avg", "p50", "p95", "p99")
    )
    and all(
        isinstance(storage_recall.get(key), (int, float))
        and storage_recall[key] > 0
        for key in ("avg", "p50", "p95", "p99")
    )
)
raise SystemExit(0 if ok else 1)
PY
[[ $? -eq 0 ]] || touch "$EXP/EXPERIMENT_FAILED"

if [[ ! -e "$EXP/EXPERIMENT_FAILED" ]]; then
  "$PY" "$TOOLS/freeze_canonical_artifacts.py" "$EXP" \
    >"$EXP/runtime/freeze_canonical_artifacts.log" 2>&1 \
    || touch "$EXP/EXPERIMENT_FAILED"
fi

curl -fsS -H 'Authorization: Bearer mem2-extract' "http://127.0.0.1:${EXTRACT_CHAT_PORT}/metrics" >"$EXP/runtime/extract_chat_metrics.json" 2>/dev/null || true
curl -fsS -H 'Authorization: Bearer mem2-qa' "http://127.0.0.1:${QA_CHAT_PORT}/metrics" >"$EXP/runtime/answer_judge_chat_metrics.json" 2>/dev/null || true
curl -fsS "http://127.0.0.1:${BGE_PORT}/metrics" >"$EXP/runtime/cloud_bge_metrics.json" 2>/dev/null || true

if [[ ! -e "$EXP/EXPERIMENT_FAILED" ]]; then
  sha256sum \
    "$EXP/runtime/stage_summary.json" \
    "$EXP/runtime/manifest.txt" \
    "$EXP/runtime/code_hashes.txt" \
    "$EXP/runtime/canonical_artifact_manifest.json" \
    >"$EXP/runtime/final_hashes.txt"
  touch "$EXP/LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE"
  touch "$EXP/EXPERIMENT_COMPLETE"
  "$PY" "$TOOLS/update_state.py" "$STATE" complete "$COMMIT" "$REPO" "$EXP" "$NUM_SHARDS"
  if [[ "${AUTO_PUBLISH_RESULTS:-0}" == 1 ]]; then
    if ! "$TOOLS/publish_completed_result.sh" "$EXP" \
      >"$EXP/runtime/gitcode_publish.log" 2>&1; then
      touch "$EXP/runtime/GITCODE_PUBLISH_FAILED"
    fi
  fi
else
  "$PY" "$TOOLS/update_state.py" "$STATE" failed "$COMMIT" "$REPO" "$EXP" "$NUM_SHARDS"
fi
