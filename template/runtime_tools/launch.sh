#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 --exp PATH --commit SHA --run-date YYYYMMDD --fingerprint SHA [--num-shards N] [--skip-preflight true|false] [--resume]" >&2
}

EXP=
COMMIT=
RUN_DATE=
NUM_SHARDS=20
SKIP_PREFLIGHT=false
FINGERPRINT=
RESUME=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --exp) EXP=$2; shift 2 ;;
    --commit) COMMIT=$2; shift 2 ;;
    --run-date) RUN_DATE=$2; shift 2 ;;
    --num-shards) NUM_SHARDS=$2; shift 2 ;;
    --fingerprint) FINGERPRINT=$2; shift 2 ;;
    --skip-preflight) SKIP_PREFLIGHT=$2; shift 2 ;;
    --resume) RESUME=1; shift ;;
    *) usage; exit 2 ;;
  esac
done
[[ "$SKIP_PREFLIGHT" == true || "$SKIP_PREFLIGHT" == false ]] || { usage; exit 2; }
[[ -n "$EXP" && -n "$COMMIT" && "$RUN_DATE" =~ ^[0-9]{8}$ ]] || { usage; exit 2; }
[[ "$NUM_SHARDS" =~ ^[0-9]+$ ]] || exit 2
(( NUM_SHARDS >= 1 && NUM_SHARDS <= 32 )) || { echo "num_shards must be 1..32" >&2; exit 2; }
[[ "$FINGERPRINT" =~ ^[0-9a-f]{64}$ ]] || { echo "fingerprint is required" >&2; exit 2; }

TOOLS=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$TOOLS/.." && pwd)
CONFIG=${MEM2_LME_CONFIG:-}
[[ -n "$CONFIG" && -f "$CONFIG" ]] || { echo "MEM2_LME_CONFIG is missing" >&2; exit 2; }
# shellcheck disable=SC1090
source "$CONFIG"
PY=$PYTHON_BIN
STATE="$BASE/nightly/state.json"
COMMIT_SHORT=${COMMIT:0:8}
export RUN_FINGERPRINT="$FINGERPRINT"

[[ "$(git -C "$REPO" rev-parse HEAD)" == "$COMMIT" ]] || exit 3
[[ -z "$(git -C "$REPO" status --short -- jiuwen_memory)" ]] || { echo "jiuwen_memory must remain zero-diff" >&2; exit 3; }
if (( RESUME )); then
  [[ -d "$EXP" && -s "$TOOLS/run.env" && -s "$EXP/runtime/manifest.txt" ]] || {
    echo "missing frozen run artifacts: $EXP" >&2; exit 3;
  }
  grep -qx "run_fingerprint=$FINGERPRINT" "$EXP/runtime/manifest.txt" || {
    echo "run fingerprint mismatch: $EXP" >&2; exit 3;
  }
  [[ ! -e "$EXP/EXPERIMENT_COMPLETE" ]] || { echo "result already complete: $EXP" >&2; exit 3; }
  requested_exp=$EXP
  requested_commit=$COMMIT
  requested_shards=$NUM_SHARDS
  requested_date=$RUN_DATE
  requested_repo=$REPO
  requested_skip_preflight=$SKIP_PREFLIGHT
  source "$TOOLS/run.env"
  [[ "$EXP" == "$requested_exp" && "$COMMIT" == "$requested_commit" \
    && "$NUM_SHARDS" == "$requested_shards" && "$RUN_DATE" == "$requested_date" \
    && "$REPO" == "$requested_repo" && "$RUN_FINGERPRINT" == "$FINGERPRINT" \
    && "$SKIP_PREFLIGHT" == "$requested_skip_preflight" ]] || {
    echo "frozen run.env does not match requested resume" >&2; exit 3;
  }
else
  [[ ! -e "$EXP" ]] || { echo "fresh result exists: $EXP" >&2; exit 3; }
fi
for key in "$CHAT_KEY_FILE" "$EMBED_KEY_FILE"; do
  [[ -s "$key" && "$(stat -c %a "$key")" == 600 ]] || exit 4
done
for port in "$REDIS_PORT" "$BGE_PORT" "$EXTRACT_CHAT_PORT" "$QA_CHAT_PORT"; do
  if ss -ltnH | awk '{print $4}' | grep -qE "(^|:)${port}$"; then
    echo "port already in use: $port" >&2
    exit 5
  fi
done

mkdir -p "$EXP/runtime" "$EXP/shards"
if (( ! RESUME )); then
cat >"$TOOLS/run.env" <<EOF
BASE='$BASE'
REPO='$REPO'
EXP='$EXP'
TOOLS='$TOOLS'
PY='$PY'
RUN_DATE='$RUN_DATE'
COMMIT_SHORT='$COMMIT_SHORT'
COMMIT='$COMMIT'
REDIS_PORT='$REDIS_PORT'
BGE_PORT='$BGE_PORT'
EXTRACT_CHAT_PORT='$QA_CHAT_PORT'
QA_CHAT_PORT='$QA_CHAT_PORT'
CHAT_MODEL='$CHAT_MODEL'
EXTRACT_REASONING_EFFORT='$EXTRACT_REASONING_EFFORT'
ANSWER_JUDGE_REASONING_EFFORT='$ANSWER_JUDGE_REASONING_EFFORT'
CHAT_TOKEN_LIMIT_ENABLED='$CHAT_TOKEN_LIMIT_ENABLED'
SKIP_PREFLIGHT='$SKIP_PREFLIGHT'
EMBED_MODEL='$EMBED_MODEL'
MILVUS_LOW='$MILVUS_LOW'
MILVUS_HIGH='$MILVUS_HIGH'
MILVUS_EXPECTED_VERSION='$MILVUS_EXPECTED_VERSION'
ES_URL='$ES_URL'
STATE='$STATE'
RUN_FINGERPRINT='$FINGERPRINT'
NUM_SHARDS='${AFFINITY_LANES:-4}'
AFFINITY_LANES='${AFFINITY_LANES:-4}'
AFFINITY_WORKERS_PER_LANE='${AFFINITY_WORKERS_PER_LANE:-8}'
SAMPLE_ATTEMPTS='$SAMPLE_ATTEMPTS'
RECOVERY_ROUNDS='$RECOVERY_ROUNDS'
ANSWER_MAX_TOKENS='$ANSWER_MAX_TOKENS'
JUDGE_MAX_TOKENS='$JUDGE_MAX_TOKENS'
EOF

{
  echo protocol=mem2.0-nightly-hybrid91p8-scleaned500-fullhaystack
  echo run_revision=hybrid91p8-scleaned-r1
  echo run_fingerprint="$FINGERPRINT"
  echo official_commit="$COMMIT"
  echo dataset_sha256="$(sha256sum "$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json" | awk '{print $1}')"
  echo dataset=longmemeval_s_cleaned
  echo context_mode=full_haystack
  echo all_haystack_sessions_ingested=true
  echo oracle_sessions=false
  echo source_core=official-mem2.0-clean
  echo evaluation_overlay=previous-nightly-plus-gitcode91p8-selected-six
  echo gitcode_reference_commit=844eef328f63784b571c590962318203d2e7c640
  echo granularity=dialogue_turn
  echo dialogue_turn_max_chars=4096
  echo oversized_dialogue_turn=sentence-fallback-with-bounded-prior-context
  echo chunk_size=1024
  echo recall_top_k=200
  echo reported_cutoffs=10,20,50
  echo answer_call_order=50,10,20
  echo answer_context_order=rrf-retrieval-order-after-cutoff
  echo post_retrieval_time_sort=false
  echo primary_latency_metric=memory_retrieval_e2e_wall_ms
  echo memory_retrieval_e2e_wall_boundary=public-MemoryAPI-search-or-recall-call
  echo memory_retrieval_e2e_wall_includes=query-parse-embedding-multichannel-recall-fusion-materialization-disclosure
  echo memory_retrieval_e2e_wall_excludes=evaluator-temporal-inspect-context-answer-judge
  echo diagnostic_latency_metric=storage_recall_wall_ms
  echo storage_recall_wall_boundary=PipelineRetriever-storage.recall-only
  echo num_shards="$NUM_SHARDS"
  echo scheduler=affinity
  echo affinity_lanes="${AFFINITY_LANES:-4}"
  echo affinity_workers_per_lane="${AFFINITY_WORKERS_PER_LANE:-8}"
  echo rrf=vector2-keyword1-k20
  echo rerank=false
  echo metric=IP
  echo llm_model="$CHAT_MODEL"
  echo extraction_thinking=enabled
  echo extraction_reasoning_effort="$EXTRACT_REASONING_EFFORT"
  echo chat_token_limit_enabled="$CHAT_TOKEN_LIMIT_ENABLED"
  echo skip_preflight_sample0="$SKIP_PREFLIGHT"
  if [[ "$CHAT_TOKEN_LIMIT_ENABLED" == false ]]; then
    echo chat_output_token_limit=upstream-default
  fi
  echo extraction_fidelity_mode=false
  echo retain_source=false
  echo answer_thinking=enabled
  echo judge_thinking=enabled
  echo answer_reasoning_effort="$ANSWER_JUDGE_REASONING_EFFORT"
  echo judge_reasoning_effort="$ANSWER_JUDGE_REASONING_EFFORT"
  echo answer_temperature=0.0
  echo answer_prompt_sha256=59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf
  echo judge_prompt_sha256=c4dc2f6e34e92f9958b62222a0ed520b3ce80dede68bba164dc7961c27dae515
  echo answer_max_tokens="$ANSWER_MAX_TOKENS"
  echo judge_max_tokens="$JUDGE_MAX_TOKENS"
  echo extraction_chat_concurrency="$CHAT_CONCURRENCY"
  echo answer_judge_chat_concurrency="$CHAT_CONCURRENCY"
  echo local_tpm_guard=disabled
  echo embedder="$EMBED_MODEL-$EMBED_DIMENSION"
  echo bge_max_concurrency="$BGE_CONCURRENCY"
  echo bge_rpm_limit="${BGE_RPM_LIMIT:-2000}"
  echo bge_tpm_limit="${BGE_TPM_LIMIT:-500000}"
  echo milvus_servers="$MILVUS_LOW,$MILVUS_HIGH"
  echo sample_attempts="$SAMPLE_ATTEMPTS"
  echo targeted_recovery_rounds="$RECOVERY_ROUNDS"
  echo artifact_schema=longmemeval_lossless_evidence_v1
  echo pre_dedup_artifact=extractor-candidates-and-built-memory-units
  echo persisted_memory_units_artifact=exact-MemoryAPI-list-after-ingest-before-recall
  echo started_at="$(date --iso-8601=seconds)"
} >"$EXP/runtime/manifest.txt"

sha256sum \
  "$REPO/evaluation/configs/longmemeval_0804.yml" \
  "$REPO/evaluation/benchmark/longmemeval_adapter.py" \
  "$REPO/evaluation/core/harness.py" \
  "$REPO/evaluation/core/no_source.py" \
  "$REPO/evaluation/core/audit_artifacts.py" \
  "$REPO/evaluation/core/report.py" \
  "$REPO/evaluation/core/runner.py" \
  "$REPO/evaluation/core/types.py" \
  "$REPO/evaluation/metrics/perf_metrics.py" \
  "$REPO/evaluation/metrics/mem0_longmemeval_prompt.py" \
  "$REPO/evaluation/metrics/llm_judge.py" \
  "$REPO/evaluation/scripts/run_e2e_eval.py" \
  "$TOOLS/run_shard.sh" "$TOOLS/check_attempt_health.py" \
  "$TOOLS/unified_chat_proxy.py" "$TOOLS/proxy_runtime.py" \
  "$TOOLS/make_proxy_config.py" "$TOOLS/run_affinity.py" \
  "$TOOLS/finalize_attempt.py" \
  "$TOOLS/freeze_canonical_artifacts.py" \
  "$TOOLS/validate_sample.py" "$TOOLS/summarize.py" \
  >"$EXP/runtime/code_hashes.txt"
fi

cleanup_on_failure() {
  [[ -e "$EXP/EXPERIMENT_COMPLETE" ]] && return
  touch "$EXP/EXPERIMENT_FAILED"
  "$PY" "$TOOLS/update_state.py" "$STATE" failed "$COMMIT" "$REPO" "$EXP" "$NUM_SHARDS" 2>/dev/null || true
  for file in "$EXP"/runtime/{qa_chat_proxy,extract_chat_proxy,cloud_bge,redis}.pid; do
    [[ -s "$file" ]] && kill -TERM "$(cat "$file")" 2>/dev/null || true
  done
}
trap cleanup_on_failure EXIT
if (( RESUME )); then
  rm -f "$EXP/EXPERIMENT_FAILED"
  date --iso-8601=seconds >>"$EXP/runtime/resumed_at.txt"
fi
"$PY" "$TOOLS/update_state.py" "$STATE" running "$COMMIT" "$REPO" "$EXP" "$NUM_SHARDS"
# The starter lock only covers preparation and the transition to running.
exec 9>&-

mkdir -p "$EXP/runtime/redis-data"
"$REDIS_BIN" --port "$REDIS_PORT" --bind 127.0.0.1 --protected-mode yes \
  --databases 32 --dir "$EXP/runtime/redis-data" --save '' --appendonly no \
  >"$EXP/runtime/redis.log" 2>&1 &
echo $! >"$EXP/runtime/redis.pid"
RUNTIME_CONFIG="$EXP/runtime/proxy_runtime_config.json"
if [[ ! -s "$RUNTIME_CONFIG" ]]; then
  "$PY" "$TOOLS/make_proxy_config.py" --output "$RUNTIME_CONFIG" \
    --chat-key-file "$CHAT_KEY_FILE" --embed-key-file "$EMBED_KEY_FILE" \
    --llm-concurrency "$CHAT_CONCURRENCY" --bge-concurrency "$BGE_CONCURRENCY" \
    --rpm-limit "${BGE_RPM_LIMIT:-2000}" --tpm-limit "${BGE_TPM_LIMIT:-500000}" \
    --rate-limit-scope "${BGE_RATE_LIMIT_SCOPE:-per_token}"
fi
"$PY" "$TOOLS/cloud_bge_proxy.py" --port "$BGE_PORT" \
  --upstream-url "$EMBED_UPSTREAM_URL" \
  --model "$EMBED_MODEL" --dimension "$EMBED_DIMENSION" --timeout 300 \
  --runtime-config "$RUNTIME_CONFIG" --state-file "$EXP/runtime/embedding_proxy_state.json" \
  --audit-jsonl "$EXP/runtime/siliconflow_bge_audit.jsonl" \
  >"$EXP/runtime/cloud_bge.log" 2>&1 &
echo $! >"$EXP/runtime/cloud_bge.pid"
"$PY" "$TOOLS/unified_chat_proxy.py" --port "$QA_CHAT_PORT" \
  --upstream-base-url "$CHAT_UPSTREAM_URL" \
  --upstream-model "$CHAT_MODEL" \
  --extract-reasoning-effort "$EXTRACT_REASONING_EFFORT" \
  --answer-judge-reasoning-effort "$ANSWER_JUDGE_REASONING_EFFORT" \
  --token-limit-enabled "$CHAT_TOKEN_LIMIT_ENABLED" \
  --max-output-tokens "$ANSWER_MAX_TOKENS" --timeout 1800 \
  --transient-retry-max-attempts 12 --transient-retry-max-elapsed-seconds 1800 \
  --runtime-config "$RUNTIME_CONFIG" --state-file "$EXP/runtime/llm_proxy_state.json" \
  --audit-jsonl "$EXP/runtime/unified_chat_audit.jsonl" \
  >"$EXP/runtime/answer_judge_chat_proxy.log" 2>&1 &
echo $! >"$EXP/runtime/qa_chat_proxy.pid"

healthy=0
for _ in $(seq 1 180); do
  if "$PY" -c "import redis; assert redis.Redis(port=$REDIS_PORT).ping()" >/dev/null 2>&1 \
    && curl -fsS "http://127.0.0.1:$BGE_PORT/health" >/dev/null \
    && curl -fsS "http://127.0.0.1:$EXTRACT_CHAT_PORT/health" >/dev/null \
    && curl -fsS "http://127.0.0.1:$QA_CHAT_PORT/health" >/dev/null \
    && curl -fsS "$ES_URL/_cluster/health?wait_for_status=yellow&timeout=5s" >/dev/null \
    && "$PY" -c "from pymilvus import MilvusClient; assert MilvusClient(uri='$MILVUS_LOW').get_server_version() == '$MILVUS_EXPECTED_VERSION'; assert MilvusClient(uri='$MILVUS_HIGH').get_server_version() == '$MILVUS_EXPECTED_VERSION'" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 2
done
[[ "$healthy" == 1 ]] || { touch "$EXP/EXPERIMENT_FAILED"; exit 6; }

"$PY" "$TOOLS/reasoning_mode_probe.py" "$EXTRACT_CHAT_PORT" "$QA_CHAT_PORT" "$EXP/runtime/reasoning_mode_probe.json" "$CHAT_MODEL"
curl -fsS -X POST -H 'Authorization: Bearer mem2-extract' "http://127.0.0.1:$EXTRACT_CHAT_PORT/metrics/reset" >/dev/null
curl -fsS -X POST -H 'Authorization: Bearer mem2-qa' "http://127.0.0.1:$QA_CHAT_PORT/metrics/reset" >/dev/null

mkdir -p "$EXP/shards/shard0"
if [[ "$SKIP_PREFLIGHT" == false ]] \
  && { (( ! RESUME )) || [[ ! -e "$EXP/PREFLIGHT_SAMPLE0_RETRIEVAL_E2E_PASSED" ]]; }; then
  NIGHTLY_SAMPLE_FILTER=0 "$TOOLS/run_shard.sh" 0 1 >>"$EXP/runtime/preflight_sample0.log" 2>&1
  preflight_attempt=$(cat "$EXP/shards/shard0/samples/s000/canonical_attempt.txt")
  "$PY" "$TOOLS/validate_sample.py" \
    "$EXP/shards/shard0/samples/s000/result.json" \
    "$EXP/shards/shard0/samples/s000/attempt${preflight_attempt}"
  rm -f "$EXP/shards/shard0/SHARD_DONE" "$EXP/shards/shard0/finished_at.txt"
  touch "$EXP/PREFLIGHT_SAMPLE0_RETRIEVAL_E2E_PASSED"
fi

if (( RESUME )); then
  # Clear every old completion marker before any worker or finalizer can start.
  rm -f "$EXP/shards"/shard*/SHARD_DONE "$EXP/shards"/shard*/finished_at.txt
fi
nohup "$PY" "$TOOLS/run_affinity.py" --samples-file "$TOOLS/samples_full.txt" \
  --tools-dir "$TOOLS" --lanes "${AFFINITY_LANES:-4}" \
  --workers-per-lane "${AFFINITY_WORKERS_PER_LANE:-8}" \
  --exp "$EXP" \
  >>"$EXP/runtime/affinity.log" 2>&1 &
echo $! >"$EXP/runtime/affinity.pid"
nohup "$TOOLS/finalize.sh" "${AFFINITY_LANES:-4}" >>"$EXP/runtime/finalizer.nohup.log" 2>&1 &
echo $! >"$EXP/runtime/finalizer.nohup.pid"
trap - EXIT
echo "LAUNCHED commit=$COMMIT num_shards=$NUM_SHARDS exp=$EXP"
