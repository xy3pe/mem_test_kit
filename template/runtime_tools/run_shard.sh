#!/usr/bin/env bash
set -uo pipefail

[[ $# -eq 2 ]] || { echo "usage: $0 SHARD NUM_SHARDS" >&2; exit 2; }
SHARD=$1
NUM_SHARDS=$2
TOOLS=$(cd "$(dirname "$0")" && pwd)
# shellcheck disable=SC1091
source "$TOOLS/run.env"

[[ "$SHARD" =~ ^[0-9]+$ && "$NUM_SHARDS" =~ ^[0-9]+$ ]] || exit 2
(( NUM_SHARDS >= 1 && NUM_SHARDS <= 32 && SHARD < NUM_SHARDS )) || exit 2

OUT="$EXP/shards/shard${SHARD}"
DATA="$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json"
CONFIG="$REPO/evaluation/configs/longmemeval_0804.yml"
mkdir -p "$OUT/samples"
echo $$ >"$OUT/launcher.pid"
date --iso-8601=seconds >"$OUT/started_at.txt"
sleep "$((SHARD * 2))"

export API_BASE="http://127.0.0.1:${EXTRACT_CHAT_PORT}/v1" API_KEY=mem2-extract MODEL_NAME="$CHAT_MODEL"
export JUDGE_BASE_URL="http://127.0.0.1:${QA_CHAT_PORT}/v1" JUDGE_API_KEY=mem2-qa JUDGE_MODEL="$CHAT_MODEL"
export EMBED_BASE_URL="http://127.0.0.1:${BGE_PORT}/v1" EMBED_API_KEY=mem2-local EMBED_MODEL_NAME="$EMBED_MODEL"
export ES_HOSTS="$ES_URL" PYTHONPATH="$REPO"
SPLIT=$(((NUM_SHARDS + 1) / 2))
if (( SHARD < SPLIT )); then
  export MEM2_MILVUS_URI="$MILVUS_LOW"
else
  export MEM2_MILVUS_URI="$MILVUS_HIGH"
fi

wait_services() {
  for _ in $(seq 1 120); do
    if "$PY" -c "import redis; assert redis.Redis(port=${REDIS_PORT}).ping()" >/dev/null 2>&1 \
      && curl -fsS "http://127.0.0.1:${BGE_PORT}/health" >/dev/null \
      && curl -fsS "http://127.0.0.1:${EXTRACT_CHAT_PORT}/health" >/dev/null \
      && curl -fsS "http://127.0.0.1:${QA_CHAT_PORT}/health" >/dev/null \
      && "$PY" -c "from pymilvus import MilvusClient; assert MilvusClient(uri='$MEM2_MILVUS_URI').get_server_version() == '$MILVUS_EXPECTED_VERSION'" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

while read -r SAMPLE; do
  [[ -n "$SAMPLE" ]] || continue
  [[ -z "${NIGHTLY_SAMPLE_FILTER:-}" || "$SAMPLE" == "$NIGHTLY_SAMPLE_FILTER" ]] || continue
  (( SAMPLE % NUM_SHARDS == SHARD )) || continue
  TAG=$(printf '%03d' "$SAMPLE")
  SAMPLE_OUT="$OUT/samples/s${TAG}"
  [[ -e "$SAMPLE_OUT/COMPLETE" ]] && continue
  mkdir -p "$SAMPLE_OUT"
  rm -f "$SAMPLE_OUT/FAILED"
  sample_complete=0
  attempt_offset=${RECOVERY_ATTEMPT_OFFSET:-0}
  # Keep previous attempts intact when retrying a sample in a later invocation.
  attempt_offset=$("$PY" - "$SAMPLE_OUT" "$attempt_offset" <<'PY'
import sys
from pathlib import Path
attempts = [
    int(path.name[7:])
    for path in Path(sys.argv[1]).glob("attempt*")
    if path.is_dir() and path.name[7:].isdigit()
]
print(max([int(sys.argv[2]), *attempts]))
PY
  )
  for local_attempt in $(seq 1 "$SAMPLE_ATTEMPTS"); do
    ATTEMPT=$((attempt_offset + local_attempt))
    ATTEMPT_OUT="$SAMPLE_OUT/attempt${ATTEMPT}"
    mkdir -p "$ATTEMPT_OUT"
    NAME="nightly_$(basename "$EXP")_${COMMIT_SHORT}_s${SHARD}_q${TAG}_a${ATTEMPT}"
    wait_services || { sleep 60; continue; }
    export REDIS_URL="redis://127.0.0.1:${REDIS_PORT}/${SHARD}"
    export ES_FULLTEXT_INDEX="${NAME}_l2" ES_FULLTEXT_INDEX_L0="${NAME}_l0" ES_FULLTEXT_INDEX_L1="${NAME}_l1"
    export MEM2_MILVUS_COLLECTION="${NAME}_l2" MEM2_MILVUS_COLLECTION_L0="${NAME}_l0" MEM2_MILVUS_COLLECTION_L1="${NAME}_l1"
    export LME_AUDIT_SAMPLE="s${TAG}/attempt${ATTEMPT}"
    export LME_CLIENT_API_AUDIT_PATH="$ATTEMPT_OUT/api_audit.jsonl"
    printf '%s START sample=%s attempt=%s milvus=%s\n' "$(date --iso-8601=seconds)" "$SAMPLE" "$ATTEMPT" "$MEM2_MILVUS_URI" >>"$OUT/stage.log"
    cd "$REPO" || exit 3
    "$PY" evaluation/scripts/run_e2e_eval.py \
      --dataset longmemeval --data "$DATA" --samples "$SAMPLE" \
      --granularity dialogue_turn --dialogue-turn-max-chars 4096 \
      --recall-top-k 200 \
      --answer-cutoff 50 --answer-cutoffs 50,10,20 \
      --scope-org "nightly-${RUN_DATE}-${COMMIT_SHORT}-${NAME}" --infer --concurrency 1 \
      --answer-temperature 0.0 --answer-max-tokens "$ANSWER_MAX_TOKENS" \
      --judge-max-tokens "$JUDGE_MAX_TOKENS" \
      --llm-timeout 1800 --config "$CONFIG" --json "$ATTEMPT_OUT/result.json" \
      --artifact-dir "$ATTEMPT_OUT/artifacts" \
      >"$ATTEMPT_OUT/run.log" 2>&1
    rc=$?
    degraded=0
    if ! "$PY" "$TOOLS/check_attempt_health.py" \
      "$ATTEMPT_OUT/run.log" "$ATTEMPT_OUT/retrieval_health.json"; then
      degraded=1
    fi
    valid=1
    if [[ "$rc" -eq 0 && "$degraded" -eq 0 && -s "$ATTEMPT_OUT/result.json" ]]; then
      if "$PY" "$TOOLS/finalize_attempt.py" "$ATTEMPT_OUT"; then
        "$PY" "$TOOLS/validate_sample.py" "$ATTEMPT_OUT/result.json" "$ATTEMPT_OUT"
        valid=$?
      fi
    fi
    for index in "$ES_FULLTEXT_INDEX" "$ES_FULLTEXT_INDEX_L0" "$ES_FULLTEXT_INDEX_L1"; do
      curl -fsS -X DELETE "$ES_URL/$index" >/dev/null 2>&1 || true
    done
    "$PY" "$TOOLS/drop_attempt_collections.py" || true
    if [[ "$valid" -eq 0 ]]; then
      cp "$ATTEMPT_OUT/result.json" "$SAMPLE_OUT/result.json"
      echo "$ATTEMPT" >"$SAMPLE_OUT/canonical_attempt.txt"
      touch "$SAMPLE_OUT/COMPLETE"
      rm -f "$SAMPLE_OUT/FAILED"
      sample_complete=1
      break
    fi
    printf '%s FAILED sample=%s attempt=%s rc=%s retrieval_degraded=%s\n' "$(date --iso-8601=seconds)" "$SAMPLE" "$ATTEMPT" "$rc" "$degraded" >>"$OUT/stage.log"
    sleep 30
  done
  [[ "$sample_complete" -eq 1 ]] || touch "$SAMPLE_OUT/FAILED"
done <"$TOOLS/samples_full.txt"
if [[ "${AFFINITY_MODE:-0}" != 1 ]]; then
  date --iso-8601=seconds >"$OUT/finished_at.txt"
  touch "$OUT/SHARD_DONE"
fi
