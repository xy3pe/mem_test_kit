#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 --exp PATH --commit SHA --run-date YYYYMMDD --identity-file PATH --run-id ID --attempt-id N [--samples-file PATH] [--memory-store-reuse-result PATH --memory-store-reuse-run-id ID] [--workers N] [--skip-preflight true|false] [--resume]" >&2
}

EXP=
COMMIT=
RUN_DATE=
WORKERS=
SKIP_PREFLIGHT=false
IDENTITY_FILE=
RUN_ID=
ATTEMPT_ID=1
SAMPLES_FILE=
MEMORY_STORE_REUSE_RESULT=${MEMORY_STORE_REUSE_RESULT:-}
MEMORY_STORE_REUSE_RUN_ID=${MEMORY_STORE_REUSE_RUN_ID:-}
RUN_LABEL=${RUN_LABEL:-nightly}
ATTEMPT_KIND=${ATTEMPT_KIND:-new_run}
RESUME=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --exp) EXP=$2; shift 2 ;;
    --commit) COMMIT=$2; shift 2 ;;
    --run-date) RUN_DATE=$2; shift 2 ;;
    --workers) WORKERS=$2; shift 2 ;;
    --identity-file) IDENTITY_FILE=$2; shift 2 ;;
    --run-id) RUN_ID=$2; shift 2 ;;
    --attempt-id) ATTEMPT_ID=$2; shift 2 ;;
    --samples-file) SAMPLES_FILE=$2; shift 2 ;;
    --memory-store-reuse-result) MEMORY_STORE_REUSE_RESULT=$2; shift 2 ;;
    --memory-store-reuse-run-id) MEMORY_STORE_REUSE_RUN_ID=$2; shift 2 ;;
    --skip-preflight) SKIP_PREFLIGHT=$2; shift 2 ;;
    --resume) RESUME=1; shift ;;
    *) usage; exit 2 ;;
  esac
done
[[ "$SKIP_PREFLIGHT" == true || "$SKIP_PREFLIGHT" == false ]] || { usage; exit 2; }
[[ "$RUN_LABEL" =~ ^[A-Za-z0-9_-]+$ ]] || { usage; exit 2; }
[[ "$ATTEMPT_KIND" == new_run || "$ATTEMPT_KIND" == new_attempt ]] || { usage; exit 2; }
[[ -n "$EXP" && -n "$COMMIT" && -n "$IDENTITY_FILE" && -n "$RUN_ID" && "$RUN_DATE" =~ ^[0-9]{8}$ ]] || { usage; exit 2; }
[[ "$ATTEMPT_ID" =~ ^[0-9]+$ ]] || { usage; exit 2; }

TOOLS=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$TOOLS/.." && pwd)
SAMPLES_FILE=${SAMPLES_FILE:-"$TOOLS/samples_full.txt"}
[[ -s "$SAMPLES_FILE" ]] || { echo "samples file is missing: $SAMPLES_FILE" >&2; exit 2; }
if [[ -n "$MEMORY_STORE_REUSE_RESULT" || -n "$MEMORY_STORE_REUSE_RUN_ID" ]]; then
  [[ -n "$MEMORY_STORE_REUSE_RESULT" && -n "$MEMORY_STORE_REUSE_RUN_ID" ]] || {
    echo "memory-store reuse result and run id must be provided together" >&2
    exit 2
  }
  [[ -d "$MEMORY_STORE_REUSE_RESULT" ]] || {
    echo "memory-store reuse source is missing: $MEMORY_STORE_REUSE_RESULT" >&2
    exit 2
  }
fi
RUNTIME_CONFIG=${MEM2_LME_CONFIG:-}
[[ -n "$RUNTIME_CONFIG" && -f "$RUNTIME_CONFIG" ]] || {
  echo "MEM2_LME_CONFIG is missing" >&2
  exit 2
}
REQUESTED_SAMPLES_FILE=$SAMPLES_FILE
REQUESTED_MEMORY_STORE_REUSE_RESULT=$MEMORY_STORE_REUSE_RESULT
REQUESTED_MEMORY_STORE_REUSE_RUN_ID=$MEMORY_STORE_REUSE_RUN_ID
# shellcheck disable=SC1090
source "$RUNTIME_CONFIG"
SAMPLES_FILE=$REQUESTED_SAMPLES_FILE
if [[ -n "$REQUESTED_MEMORY_STORE_REUSE_RESULT" ]]; then
  MEMORY_STORE_REUSE_RESULT=$REQUESTED_MEMORY_STORE_REUSE_RESULT
  MEMORY_STORE_REUSE_RUN_ID=$REQUESTED_MEMORY_STORE_REUSE_RUN_ID
fi
EVAL_CONFIG="$REPO/evaluation/configs/longmemeval_0804.yml"
[[ -f "$EVAL_CONFIG" ]] || { echo "evaluation config is missing: $EVAL_CONFIG" >&2; exit 2; }
PY=$PYTHON_BIN
STATE="$BASE/nightly/state.json"
COMMIT_SHORT=${COMMIT:0:8}
REDIS_DATA_DIR=${REDIS_DATA_DIR:-"$CACHE_ROOT/memory-store/redis-aof"}
REDIS_APPENDONLY=${REDIS_APPENDONLY:-yes}
MEMORY_STORE_ROOTS=${MEMORY_STORE_ROOTS:-"$BASE/results"}
MODEL_IO_CAPTURE_ENABLED=${MODEL_IO_CAPTURE_ENABLED:-false}
MODEL_IO_CAPTURE_STAGES=${MODEL_IO_CAPTURE_STAGES:-dedup.batch,dedup.single}
MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE=${MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE:-32}
MODEL_IO_CAPTURE_MAX_CASE_BYTES=${MODEL_IO_CAPTURE_MAX_CASE_BYTES:-262144}
EXTRACT_THINKING_ENABLED=${EXTRACT_THINKING_ENABLED:-true}
WORKERS=${WORKERS:-${SCHEDULER_MAX_WORKERS:-32}}
SCHEDULER_QUEUE_LIMIT=${SCHEDULER_QUEUE_LIMIT:-2048}
SCHEDULER_LEASE_SECONDS=${SCHEDULER_LEASE_SECONDS:-43200}
SCHEDULER_MAX_ATTEMPTS=${SCHEDULER_MAX_ATTEMPTS:-2}
SCHEDULER_PRIORITY=${SCHEDULER_PRIORITY:-100}
CAMPAIGN_MAX_ACTIVE_RUNS=${CAMPAIGN_MAX_ACTIVE_RUNS:-4}
CAMPAIGN_TOTAL_WORKERS=${CAMPAIGN_TOTAL_WORKERS:-32}
[[ "$WORKERS" =~ ^[0-9]+$ ]] || { echo "workers must be an integer" >&2; exit 2; }
(( WORKERS >= 1 && WORKERS <= 40 )) || { echo "workers must be 1..40" >&2; exit 2; }
[[ "$SCHEDULER_QUEUE_LIMIT" =~ ^[0-9]+$ ]] && (( SCHEDULER_QUEUE_LIMIT >= 1 )) || {
  echo "SCHEDULER_QUEUE_LIMIT must be positive" >&2; exit 2;
}
[[ "$SCHEDULER_LEASE_SECONDS" =~ ^[0-9]+$ ]] && (( SCHEDULER_LEASE_SECONDS >= 1 )) || {
  echo "SCHEDULER_LEASE_SECONDS must be positive" >&2; exit 2;
}
[[ "$SCHEDULER_MAX_ATTEMPTS" =~ ^[0-9]+$ ]] && (( SCHEDULER_MAX_ATTEMPTS >= 1 )) || {
  echo "SCHEDULER_MAX_ATTEMPTS must be positive" >&2; exit 2;
}
[[ "$SCHEDULER_PRIORITY" =~ ^[0-9]+$ ]] || { echo "SCHEDULER_PRIORITY must be an integer" >&2; exit 2; }
[[ "$REDIS_APPENDONLY" == yes ]] || {
  echo "REDIS_APPENDONLY must be yes for retained memory stores" >&2; exit 2;
}
[[ -n "${ANSWER_JUDGE_MODEL:-}" ]] || {
  echo "ANSWER_JUDGE_MODEL is required" >&2; exit 2;
}
[[ "$EXTRACT_THINKING_ENABLED" == true || "$EXTRACT_THINKING_ENABLED" == false ]] || {
  echo "EXTRACT_THINKING_ENABLED must be true or false" >&2; exit 2;
}
if [[ "$EXTRACT_THINKING_ENABLED" == false && -n "$EXTRACT_REASONING_EFFORT" ]]; then
  echo "EXTRACT_REASONING_EFFORT must be empty when thinking is disabled" >&2; exit 2;
fi
[[ "${ANSWER_JUDGE_THINKING_ENABLED:-}" == true || "${ANSWER_JUDGE_THINKING_ENABLED:-}" == false ]] || {
  echo "ANSWER_JUDGE_THINKING_ENABLED must be true or false" >&2; exit 2;
}
if [[ "$ANSWER_JUDGE_THINKING_ENABLED" == false && -n "$ANSWER_JUDGE_REASONING_EFFORT" ]]; then
  echo "ANSWER_JUDGE_REASONING_EFFORT must be empty when thinking is disabled" >&2; exit 2;
fi
[[ "$MODEL_IO_CAPTURE_ENABLED" == true || "$MODEL_IO_CAPTURE_ENABLED" == false ]] || {
  echo "MODEL_IO_CAPTURE_ENABLED must be true or false" >&2; exit 2;
}
[[ "$MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE" =~ ^[0-9]+$ ]] \
  && (( MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE >= 1 )) || {
  echo "MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE must be positive" >&2; exit 2;
}
[[ "$MODEL_IO_CAPTURE_MAX_CASE_BYTES" =~ ^[0-9]+$ ]] \
  && (( MODEL_IO_CAPTURE_MAX_CASE_BYTES >= 1 )) || {
  echo "MODEL_IO_CAPTURE_MAX_CASE_BYTES must be positive" >&2; exit 2;
}

[[ -s "$IDENTITY_FILE" ]] || { echo "identity file is missing: $IDENTITY_FILE" >&2; exit 3; }
export PYTHONPATH="$REPO"
"$PY" -m evaluation.control.identity_cli verify \
  --deployment-root "$REPO" --identity-file "$IDENTITY_FILE" || exit 3
IFS=$'\t' read -r KIT_COMMIT SUT_COMMIT RELEASE_CONTRACT_SHA256 \
  METHOD_FINGERPRINT RUNTIME_DEPLOYMENT_ID POLICY_REVISIONS < <(
    "$PY" -m evaluation.control.identity_cli fields --identity-file "$IDENTITY_FILE"
  )
[[ "$SUT_COMMIT" == "$COMMIT" ]] || { echo "requested commit does not match identity" >&2; exit 3; }
IFS=',' read -r LLM_POLICY_REVISION EMBEDDING_POLICY_REVISION <<<"$POLICY_REVISIONS"
export KIT_COMMIT SUT_COMMIT RELEASE_CONTRACT_SHA256 METHOD_FINGERPRINT
export RUNTIME_DEPLOYMENT_ID LLM_POLICY_REVISION EMBEDDING_POLICY_REVISION
export RUN_ID ATTEMPT_ID IDENTITY_FILE
export RUN_DATE RUN_LABEL ATTEMPT_KIND
export SAMPLES_FILE MEMORY_STORE_REUSE_RESULT MEMORY_STORE_REUSE_RUN_ID

if (( RESUME )); then
  [[ -d "$EXP" && -s "$TOOLS/run.env" && -s "$EXP/runtime/manifest.txt" \
    && -s "$EXP/runtime/identity.json" ]] || {
    echo "missing frozen run artifacts: $EXP" >&2; exit 3;
  }
  cmp -s "$IDENTITY_FILE" "$EXP/runtime/identity.json" || {
    echo "run identity mismatch: $EXP" >&2; exit 3;
  }
  [[ ! -e "$EXP/EXPERIMENT_COMPLETE" ]] || { echo "result already complete: $EXP" >&2; exit 3; }
  requested_exp=$EXP
  requested_commit=$COMMIT
  requested_date=$RUN_DATE
  requested_repo=$REPO
  requested_run_id=$RUN_ID
  requested_attempt_id=$ATTEMPT_ID
  requested_run_label=$RUN_LABEL
  requested_attempt_kind=$ATTEMPT_KIND
  requested_workers=$WORKERS
  requested_skip_preflight=$SKIP_PREFLIGHT
  # shellcheck disable=SC1091
  source "$TOOLS/run.env"
  [[ "$EXP" == "$requested_exp" && "$COMMIT" == "$requested_commit" \
    && "$RUN_DATE" == "$requested_date" && "$REPO" == "$requested_repo" \
    && "$RUN_ID" == "$requested_run_id" && "$ATTEMPT_ID" == "$requested_attempt_id" \
    && "$RUN_LABEL" == "$requested_run_label" \
    && "$ATTEMPT_KIND" == "$requested_attempt_kind" ]] || {
    echo "frozen run.env does not match requested resume" >&2; exit 3;
  }
  # Operational controls may change on resume; frozen identity files stay untouched.
  WORKERS=$requested_workers
  SKIP_PREFLIGHT=$requested_skip_preflight
  "$PY" -m evaluation.control.identity_cli state-check \
    --state "$STATE" --deployment-root "$REPO" \
    --identity-file "$EXP/runtime/identity.json" || exit 3
else
  [[ ! -e "$EXP" ]] || { echo "fresh result exists: $EXP" >&2; exit 3; }
  if [[ "$SAMPLES_FILE" != "$TOOLS/samples_active.txt" ]]; then
    cp "$SAMPLES_FILE" "$TOOLS/samples_active.txt"
    SAMPLES_FILE="$TOOLS/samples_active.txt"
  fi
  [[ -s "$SAMPLES_FILE" ]] || { echo "frozen sample list is empty" >&2; exit 3; }
fi

[[ -s "$SAMPLES_FILE" ]] || { echo "samples file is missing: $SAMPLES_FILE" >&2; exit 3; }
if [[ -n "$MEMORY_STORE_REUSE_RESULT" || -n "$MEMORY_STORE_REUSE_RUN_ID" ]]; then
  [[ -n "$MEMORY_STORE_REUSE_RESULT" && -n "$MEMORY_STORE_REUSE_RUN_ID" ]] || {
    echo "frozen memory-store reuse values are incomplete" >&2
    exit 3
  }
fi
REUSE_ARGS=()
if [[ -n "$MEMORY_STORE_REUSE_RESULT" ]]; then
  REUSE_ARGS=(
    --memory-store-reuse-result "$MEMORY_STORE_REUSE_RESULT"
    --memory-store-reuse-run-id "$MEMORY_STORE_REUSE_RUN_ID"
  )
fi

# Sample processes enter through the local unified Gateways. Keep these values
# explicit: sourcing a shell config does not export its variables to children.
export MODEL_NAME="$CHAT_MODEL"
export API_BASE="http://127.0.0.1:${QA_CHAT_PORT}/v1"
export API_KEY="mem2-extract"
export JUDGE_MODEL="$ANSWER_JUDGE_MODEL"
export JUDGE_BASE_URL="$API_BASE"
export JUDGE_API_KEY="mem2-qa"
export EMBED_MODEL_NAME="$EMBED_MODEL"
export EMBED_BASE_URL="http://127.0.0.1:${BGE_PORT}/v1"
export EMBED_API_KEY="mem2-local"
export EXTRACT_THINKING_ENABLED
export EXTRACT_REASONING_EFFORT
export ANSWER_JUDGE_REASONING_EFFORT
export ANSWER_JUDGE_THINKING_ENABLED
export MODEL_IO_CAPTURE_ENABLED MODEL_IO_CAPTURE_STAGES
export MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE MODEL_IO_CAPTURE_MAX_CASE_BYTES

for key in "$CHAT_KEY_FILE" "$EMBED_KEY_FILE"; do
  [[ -s "$key" && "$(stat -c %a "$key")" == 600 ]] || exit 4
done
for port in "$REDIS_PORT" "$BGE_PORT" "$QA_CHAT_PORT"; do
  if ss -ltnH | awk '{print $4}' | grep -qE "(^|:)${port}$"; then
    echo "port already in use: $port" >&2
    exit 5
  fi
done

mkdir -p "$EXP/runtime"
RUN_STORE="$EXP/runtime/run_store.sqlite3"
ARTIFACT_ROOT="$EXP/artifacts"
EVALCTL="$REPO/evaluation/scripts/evalctl.py"
WORKER="$REPO/evaluation/scripts/scheduler_worker.py"
mkdir -p "$ARTIFACT_ROOT"
if (( ! RESUME )); then
  cp "$IDENTITY_FILE" "$EXP/runtime/identity.json"
  cat >"$TOOLS/run.env" <<EOF
BASE='$BASE'
REPO='$REPO'
EXP='$EXP'
TOOLS='$TOOLS'
PY='$PY'
EVAL_CONFIG='$EVAL_CONFIG'
RUN_DATE='$RUN_DATE'
COMMIT_SHORT='$COMMIT_SHORT'
COMMIT='$COMMIT'
RUN_ID='$RUN_ID'
ATTEMPT_ID='$ATTEMPT_ID'
IDENTITY_FILE='$IDENTITY_FILE'
RUN_LABEL='$RUN_LABEL'
ATTEMPT_KIND='$ATTEMPT_KIND'
KIT_COMMIT='$KIT_COMMIT'
SUT_COMMIT='$SUT_COMMIT'
RELEASE_CONTRACT_SHA256='$RELEASE_CONTRACT_SHA256'
METHOD_FINGERPRINT='$METHOD_FINGERPRINT'
RUNTIME_DEPLOYMENT_ID='$RUNTIME_DEPLOYMENT_ID'
LLM_POLICY_REVISION='$LLM_POLICY_REVISION'
EMBEDDING_POLICY_REVISION='$EMBEDDING_POLICY_REVISION'
REDIS_PORT='$REDIS_PORT'
REDIS_DATA_DIR='$REDIS_DATA_DIR'
REDIS_APPENDONLY='$REDIS_APPENDONLY'
MEMORY_STORE_ROOTS='$MEMORY_STORE_ROOTS'
BGE_PORT='$BGE_PORT'
QA_CHAT_PORT='$QA_CHAT_PORT'
MEMORY_SUT_PORT='${MEMORY_SUT_PORT:-18950}'
MEMORY_SUT_REQUEST_TIMEOUT_SECONDS='${MEMORY_SUT_REQUEST_TIMEOUT_SECONDS:-300}'
MEMORY_SUT_BUILD_TIMEOUT_SECONDS='${MEMORY_SUT_BUILD_TIMEOUT_SECONDS:-43200}'
MEMORY_SUT_MAX_UPSTREAM_CONCURRENCY='${MEMORY_SUT_MAX_UPSTREAM_CONCURRENCY:-20}'
CHAT_MODEL='$CHAT_MODEL'
ANSWER_JUDGE_MODEL='$ANSWER_JUDGE_MODEL'
CHAT_MAX_INFLIGHT_PER_KEY='${CHAT_MAX_INFLIGHT_PER_KEY:-10}'
CHAT_RPM_LIMIT='${CHAT_RPM_LIMIT:-60}'
CHAT_RATE_LIMIT_COOLDOWN_SECONDS='${CHAT_RATE_LIMIT_COOLDOWN_SECONDS:-60}'
CHAT_QUOTA_RESET_TIME='${CHAT_QUOTA_RESET_TIME:-00:00}'
CHAT_QUOTA_RESET_TIMEZONE='${CHAT_QUOTA_RESET_TIMEZONE:-Asia/Shanghai}'
CHAT_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS='${CHAT_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS:-3600}'
EXTRACT_REASONING_EFFORT='$EXTRACT_REASONING_EFFORT'
EXTRACT_THINKING_ENABLED='$EXTRACT_THINKING_ENABLED'
ANSWER_JUDGE_REASONING_EFFORT='$ANSWER_JUDGE_REASONING_EFFORT'
ANSWER_JUDGE_THINKING_ENABLED='$ANSWER_JUDGE_THINKING_ENABLED'
CHAT_TOKEN_LIMIT_ENABLED='$CHAT_TOKEN_LIMIT_ENABLED'
LLM_CACHE_MODE='${LLM_CACHE_MODE:-read-write}'
LLM_CACHE_PATH='${LLM_CACHE_PATH:-/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3}'
LLM_CACHE_READER_CONNECTIONS='${LLM_CACHE_READER_CONNECTIONS:-2}'
LLM_CACHE_WRITER_QUEUE_SIZE='${LLM_CACHE_WRITER_QUEUE_SIZE:-2048}'
LLM_CACHE_ZLIB_LEVEL='${LLM_CACHE_ZLIB_LEVEL:-3}'
LLM_CACHE_BUSY_TIMEOUT_MS='${LLM_CACHE_BUSY_TIMEOUT_MS:-5000}'
LLM_CACHE_WRITE_WAIT_SECONDS='${LLM_CACHE_WRITE_WAIT_SECONDS:-5}'
MODEL_IO_CAPTURE_ENABLED='$MODEL_IO_CAPTURE_ENABLED'
MODEL_IO_CAPTURE_STAGES='$MODEL_IO_CAPTURE_STAGES'
MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE='$MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE'
MODEL_IO_CAPTURE_MAX_CASE_BYTES='$MODEL_IO_CAPTURE_MAX_CASE_BYTES'
SKIP_PREFLIGHT='$SKIP_PREFLIGHT'
SAMPLES_FILE='$SAMPLES_FILE'
MEMORY_STORE_REUSE_RESULT='$MEMORY_STORE_REUSE_RESULT'
MEMORY_STORE_REUSE_RUN_ID='$MEMORY_STORE_REUSE_RUN_ID'
EMBED_MODEL='$EMBED_MODEL'
MILVUS_LOW='$MILVUS_LOW'
MILVUS_HIGH='$MILVUS_HIGH'
MILVUS_EXPECTED_VERSION='$MILVUS_EXPECTED_VERSION'
ES_URL='$ES_URL'
STATE='$STATE'
WORKERS='$WORKERS'
SCHEDULER_QUEUE_LIMIT='$SCHEDULER_QUEUE_LIMIT'
SCHEDULER_LEASE_SECONDS='$SCHEDULER_LEASE_SECONDS'
SCHEDULER_MAX_ATTEMPTS='$SCHEDULER_MAX_ATTEMPTS'
SCHEDULER_PRIORITY='$SCHEDULER_PRIORITY'
CAMPAIGN_MAX_ACTIVE_RUNS='$CAMPAIGN_MAX_ACTIVE_RUNS'
CAMPAIGN_TOTAL_WORKERS='$CAMPAIGN_TOTAL_WORKERS'
ANSWER_MAX_TOKENS='$ANSWER_MAX_TOKENS'
JUDGE_MAX_TOKENS='$JUDGE_MAX_TOKENS'
RUN_STORE='$RUN_STORE'
ARTIFACT_ROOT='$ARTIFACT_ROOT'
EOF

  {
    echo protocol=mem2.0-nightly-hybrid91p8-scleaned500-fullhaystack
    echo run_revision=hybrid91p8-scleaned-r1
    echo run_id="$RUN_ID"
    echo attempt_id="$ATTEMPT_ID"
    echo attempt_kind="$ATTEMPT_KIND"
    echo run_label="$RUN_LABEL"
    echo kit_commit="$KIT_COMMIT"
    echo sut_commit="$SUT_COMMIT"
    echo release_contract_sha256="$RELEASE_CONTRACT_SHA256"
    echo method_fingerprint="$METHOD_FINGERPRINT"
    echo runtime_deployment_id="$RUNTIME_DEPLOYMENT_ID"
    echo llm_policy_revision="$LLM_POLICY_REVISION"
    echo embedding_policy_revision="$EMBEDDING_POLICY_REVISION"
    echo identity_sha256="$(sha256sum "$EXP/runtime/identity.json" | awk '{print $1}')"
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
    echo scheduler=runstore-jobs-v1
    echo scheduler_max_workers="$WORKERS"
    echo scheduler_queue_limit="$SCHEDULER_QUEUE_LIMIT"
    echo scheduler_lease_seconds="$SCHEDULER_LEASE_SECONDS"
    echo scheduler_max_attempts="$SCHEDULER_MAX_ATTEMPTS"
    echo campaign_max_active_runs="$CAMPAIGN_MAX_ACTIVE_RUNS"
    echo campaign_total_workers="$CAMPAIGN_TOTAL_WORKERS"
    echo rrf=vector2-keyword1-k20
    echo rerank=false
    echo metric=IP
    echo llm_model="$CHAT_MODEL"
    echo answer_judge_llm_model="$ANSWER_JUDGE_MODEL"
    echo extraction_thinking="$EXTRACT_THINKING_ENABLED"
    echo extraction_reasoning_effort="$EXTRACT_REASONING_EFFORT"
    echo chat_token_limit_enabled="$CHAT_TOKEN_LIMIT_ENABLED"
    echo llm_cache_mode="${LLM_CACHE_MODE:-read-write}"
    echo llm_cache_path="${LLM_CACHE_PATH:-/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3}"
    echo llm_cache_schema_version=1
    echo llm_cache_reader_connections="${LLM_CACHE_READER_CONNECTIONS:-2}"
    echo llm_cache_writer_queue_size="${LLM_CACHE_WRITER_QUEUE_SIZE:-2048}"
    echo llm_cache_write_wait_seconds="${LLM_CACHE_WRITE_WAIT_SECONDS:-5}"
    echo model_io_capture_enabled="$MODEL_IO_CAPTURE_ENABLED"
    echo model_io_capture_stages="$MODEL_IO_CAPTURE_STAGES"
    echo model_io_capture_max_cases_per_stage="$MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE"
    echo model_io_capture_max_case_bytes="$MODEL_IO_CAPTURE_MAX_CASE_BYTES"
    echo skip_preflight_sample0="$SKIP_PREFLIGHT"
    echo samples_file="$SAMPLES_FILE"
    echo samples_file_sha256="$(sha256sum "$SAMPLES_FILE" | awk '{print $1}')"
    echo memory_store_reuse_result="$MEMORY_STORE_REUSE_RESULT"
    echo memory_store_reuse_run_id="$MEMORY_STORE_REUSE_RUN_ID"
    if [[ "$CHAT_TOKEN_LIMIT_ENABLED" == false ]]; then
      echo chat_output_token_limit=upstream-default
    fi
    echo extraction_fidelity_mode=false
    echo answer_thinking="$ANSWER_JUDGE_THINKING_ENABLED"
    echo judge_thinking="$ANSWER_JUDGE_THINKING_ENABLED"
    echo answer_reasoning_effort="$ANSWER_JUDGE_REASONING_EFFORT"
    echo judge_reasoning_effort="$ANSWER_JUDGE_REASONING_EFFORT"
    echo answer_temperature=0.0
    echo answer_prompt_sha256=59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf
    echo judge_prompt_sha256=c4dc2f6e34e92f9958b62222a0ed520b3ce80dede68bba164dc7961c27dae515
    echo answer_max_tokens="$ANSWER_MAX_TOKENS"
    echo judge_max_tokens="$JUDGE_MAX_TOKENS"
    echo extraction_chat_concurrency="$CHAT_CONCURRENCY"
    echo answer_judge_chat_concurrency="$CHAT_CONCURRENCY"
    echo llm_max_inflight_per_key="${CHAT_MAX_INFLIGHT_PER_KEY:-10}"
    echo llm_rpm_limit="${CHAT_RPM_LIMIT:-60}"
    echo local_tpm_guard=disabled
    echo embedder="$EMBED_MODEL-$EMBED_DIMENSION"
    echo bge_max_concurrency="$BGE_CONCURRENCY"
    echo bge_max_inflight_per_key="${BGE_MAX_INFLIGHT_PER_KEY:-128}"
    echo bge_rpm_limit="${BGE_RPM_LIMIT:-2000}"
    echo bge_tpm_limit="${BGE_TPM_LIMIT:-500000}"
    echo redis_appendonly="$REDIS_APPENDONLY"
    echo redis_data_dir="$REDIS_DATA_DIR"
    echo memory_store_schema=retained-v1
    echo run_store_path="runtime/run_store.sqlite3"
    echo milvus_servers="$MILVUS_LOW,$MILVUS_HIGH"
    echo artifact_schema=longmemeval_lossless_evidence_v1
    echo pre_dedup_artifact=extractor-candidates-and-built-memory-units
    echo persisted_memory_units_artifact=exact-MemoryAPI-list-after-ingest-before-recall
    echo started_at="$(date --iso-8601=seconds)"
  } >"$EXP/runtime/manifest.txt"

  "$PY" - "$EXP/runtime/identity.json" "$EXP/runtime/code_hashes.txt" <<'PY'
import json
import sys
from pathlib import Path

identity = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
lines = [
    f"{digest.removeprefix('sha256:')}  {path}\n"
    for path, digest in sorted(identity["distribution_manifest"].items())
]
Path(sys.argv[2]).write_text("".join(lines), encoding="utf-8")
PY
fi

cleanup_on_failure() {
  [[ -e "$EXP/EXPERIMENT_COMPLETE" ]] && return
  touch "$EXP/EXPERIMENT_FAILED"
  "$PY" "$TOOLS/update_state.py" "$STATE" failed "$COMMIT" "$REPO" "$EXP" "$WORKERS" 2>/dev/null || true
  for file in "$EXP"/runtime/{llm_gateway,embedding_gateway,redis}.pid; do
    [[ -s "$file" ]] && kill -TERM "$(cat "$file")" 2>/dev/null || true
  done
}
trap cleanup_on_failure EXIT
if (( RESUME )); then
  rm -f "$EXP/EXPERIMENT_FAILED"
  date --iso-8601=seconds >>"$EXP/runtime/resumed_at.txt"
fi
"$PY" "$TOOLS/update_state.py" "$STATE" running "$COMMIT" "$REPO" "$EXP" "$WORKERS"
# The starter lock only covers preparation and the transition to running.
exec 9>&-

mkdir -p "$REDIS_DATA_DIR"
"$REDIS_BIN" --port "$REDIS_PORT" --bind 127.0.0.1 --protected-mode yes \
  --databases 32 --dir "$REDIS_DATA_DIR" --save '' \
  --appendonly "$REDIS_APPENDONLY" --appendfsync everysec \
  >"$EXP/runtime/redis.log" 2>&1 &
echo $! >"$EXP/runtime/redis.pid"
GATEWAY_MANIFEST="$EXP/runtime/gateway-manifest.json"
LLM_UPSTREAM="${CHAT_UPSTREAM_URL%/}"
if [[ "$LLM_UPSTREAM" != */chat/completions ]]; then
  LLM_UPSTREAM="$LLM_UPSTREAM/chat/completions"
fi
EMBEDDING_UPSTREAM="${EMBED_UPSTREAM_URL%/}"
if [[ "$EMBEDDING_UPSTREAM" != */embeddings ]]; then
  EMBEDDING_UPSTREAM="$EMBEDDING_UPSTREAM/embeddings"
fi
if [[ ! -s "$GATEWAY_MANIFEST" ]]; then
  PYTHONPATH="$REPO" "$PY" -m gateway.config init \
    --runtime-dir "$EXP/runtime" \
    --llm-key-file "$CHAT_KEY_FILE" \
    --embedding-key-file "$EMBED_KEY_FILE" \
    --llm-port "$QA_CHAT_PORT" \
    --embedding-port "$BGE_PORT" \
    --llm-concurrency "$CHAT_CONCURRENCY" \
    --llm-max-inflight-per-key "${CHAT_MAX_INFLIGHT_PER_KEY:-10}" \
    --llm-rpm-limit "${CHAT_RPM_LIMIT:-60}" \
    --llm-rate-limit-cooldown-seconds "${CHAT_RATE_LIMIT_COOLDOWN_SECONDS:-60}" \
    --llm-upstream-url "$LLM_UPSTREAM" \
    --llm-canonical-model-id "${CHAT_CANONICAL_MODEL_ID:-$CHAT_MODEL}" \
    --llm-request-timeout-seconds "${LLM_REQUEST_TIMEOUT_SECONDS:-1800}" \
    --llm-quota-reset-time "${CHAT_QUOTA_RESET_TIME:-00:00}" \
    --llm-quota-reset-timezone "${CHAT_QUOTA_RESET_TIMEZONE:-Asia/Shanghai}" \
    --llm-quota-fallback-probe-interval-seconds "${CHAT_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS:-3600}" \
    --llm-model "$CHAT_MODEL" \
    --cache-mode "${LLM_CACHE_MODE:-read-write}" \
    --cache-path "${LLM_CACHE_PATH:-/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3}" \
    --cache-reader-connections "${LLM_CACHE_READER_CONNECTIONS:-2}" \
    --cache-writer-queue-size "${LLM_CACHE_WRITER_QUEUE_SIZE:-2048}" \
    --cache-zlib-level "${LLM_CACHE_ZLIB_LEVEL:-3}" \
    --cache-busy-timeout-ms "${LLM_CACHE_BUSY_TIMEOUT_MS:-5000}" \
    --cache-write-wait-seconds "${LLM_CACHE_WRITE_WAIT_SECONDS:-5}" \
    --embedding-concurrency "$BGE_CONCURRENCY" \
    --embedding-max-inflight-per-key "${BGE_MAX_INFLIGHT_PER_KEY:-128}" \
    --embedding-rpm-limit "${BGE_RPM_LIMIT:-2000}" \
    --embedding-tpm-limit "${BGE_TPM_LIMIT:-500000}" \
    --embedding-rate-limit-scope "${BGE_RATE_LIMIT_SCOPE:-per_token}" \
    --embedding-rate-limit-cooldown-seconds "${BGE_RATE_LIMIT_COOLDOWN_SECONDS:-30}"
fi


PYTHONPATH="$REPO" "$PY" -m gateway.embedding_gateway \
  --port "$BGE_PORT" --upstream-url "$EMBEDDING_UPSTREAM" \
  --config "$EXP/runtime/embedding-gateway.json" --manifest "$GATEWAY_MANIFEST" \
  --state-file "$EXP/runtime/embedding_gateway_state.json" \
  --audit-jsonl "$EXP/runtime/embedding_gateway_audit.jsonl" \
  --default-timeout-seconds 300 \
  >"$EXP/runtime/embedding_gateway.log" 2>&1 &
echo $! >"$EXP/runtime/embedding_gateway.pid"

PYTHONPATH="$REPO" "$PY" -m gateway.llm_gateway \
  --port "$QA_CHAT_PORT" \
  --config "$EXP/runtime/llm-gateway.json" --manifest "$GATEWAY_MANIFEST" \
  --state-file "$EXP/runtime/llm_gateway_state.json" \
  --audit-jsonl "$EXP/runtime/llm_gateway_audit.jsonl" \
  --quota-probe-payload "$EXP/runtime/llm-quota-probe.json" \
  --default-timeout-seconds 1800 \
  >"$EXP/runtime/llm_gateway.log" 2>&1 &
echo $! >"$EXP/runtime/llm_gateway.pid"

healthy=0
for _ in $(seq 1 180); do
  if "$PY" -c "import redis; assert redis.Redis(port=$REDIS_PORT).ping()" >/dev/null 2>&1 \
    && curl -fsS "http://127.0.0.1:$BGE_PORT/health" >/dev/null \
    && curl -fsS "http://127.0.0.1:$QA_CHAT_PORT/health" >/dev/null \
    && curl -fsS "$ES_URL/_cluster/health?wait_for_status=yellow&timeout=5s" >/dev/null \
    && "$PY" -c "from pymilvus import MilvusClient; assert MilvusClient(uri='$MILVUS_LOW').get_server_version() == '$MILVUS_EXPECTED_VERSION'; assert MilvusClient(uri='$MILVUS_HIGH').get_server_version() == '$MILVUS_EXPECTED_VERSION'" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 2
done
[[ "$healthy" == 1 ]] || { touch "$EXP/EXPERIMENT_FAILED"; exit 6; }

if [[ -n "$EXTRACT_REASONING_EFFORT" || -n "$ANSWER_JUDGE_REASONING_EFFORT" \
  || "$EXTRACT_THINKING_ENABLED" == false \
  || "$ANSWER_JUDGE_THINKING_ENABLED" == false ]]; then
  "$PY" "$TOOLS/reasoning_mode_probe.py" \
    "$QA_CHAT_PORT" "$EXP/runtime/reasoning_mode_probe.json" \
    "$CHAT_MODEL" "$ANSWER_JUDGE_MODEL"
fi
curl -fsS -X POST -H 'Authorization: Bearer mem2-qa' "http://127.0.0.1:$QA_CHAT_PORT/metrics/reset" >/dev/null

scheduler_init() {
  "$PY" "$EVALCTL" scheduler init \
    --run-store "$RUN_STORE" --run-id "$RUN_ID" \
    --method-fingerprint "$METHOD_FINGERPRINT" \
    --deployment-id "$RUNTIME_DEPLOYMENT_ID" \
    --run-attempt-id "$ATTEMPT_ID" \
    --max-workers "$WORKERS" \
    --queue-limit "$SCHEDULER_QUEUE_LIMIT" \
    --priority "$SCHEDULER_PRIORITY" \
    --max-attempts "$SCHEDULER_MAX_ATTEMPTS" >/dev/null
}

scheduler_state() {
  "$PY" "$EVALCTL" scheduler status \
    --run-store "$RUN_STORE" --run-id "$RUN_ID" \
    | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["state"])'
}

sample_succeeded() {
  "$PY" - "$RUN_STORE" "$RUN_ID" "$1" <<'PY'
import sys
from evaluation.storage.run_store import RunStore

store = RunStore(sys.argv[1])
sample = int(sys.argv[3])
raise SystemExit(
    0
    if any(
        task.sample_id == sample
        and task.kind == "longmemeval.sample"
        and task.status == "succeeded"
        for task in store.list_tasks(sys.argv[2])
    )
    else 1
)
PY
}

resume_scheduler_if_needed() {
  local state
  state=$(scheduler_state)
  case "$state" in
    running) ;;
    paused|draining)
      "$PY" "$EVALCTL" scheduler resume \
        --run-store "$RUN_STORE" --run-id "$RUN_ID" >/dev/null
      ;;
    cancelled)
      echo "scheduler is cancelled: $RUN_ID" >&2
      exit 3
      ;;
    *)
      echo "unknown scheduler state: $state" >&2
      exit 3
      ;;
  esac
}

scheduler_init
printf '0\n' >"$EXP/runtime/preflight_samples.txt"
if [[ "$SKIP_PREFLIGHT" == false ]] && ! sample_succeeded 0; then
  resume_scheduler_if_needed
  "$PY" "$EVALCTL" scheduler enqueue \
    --run-store "$RUN_STORE" --run-id "$RUN_ID" \
    --data "$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json" \
    --samples-file "$EXP/runtime/preflight_samples.txt" \
    --scope-org "nightly-$RUN_ID" >/dev/null
  "$PY" "$WORKER" \
    --run-store "$RUN_STORE" --artifact-root "$ARTIFACT_ROOT" \
    --run-id "$RUN_ID" --exp "$EXP" \
    --data "$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json" \
    --config "$EVAL_CONFIG" --run-attempt-id "$ATTEMPT_ID" \
    --method-fingerprint "$METHOD_FINGERPRINT" \
    --deployment-id "$RUNTIME_DEPLOYMENT_ID" \
    --workers 1 --lease-seconds "$SCHEDULER_LEASE_SECONDS" \
    --answer-max-tokens "$ANSWER_MAX_TOKENS" \
    --judge-max-tokens "$JUDGE_MAX_TOKENS" \
    --llm-timeout 1800 \
    "${REUSE_ARGS[@]}" \
    >>"$EXP/runtime/preflight_sample0.log" 2>&1 || true
  sample_succeeded 0 || {
    echo "sample-0 scheduler preflight failed" >&2
    exit 3
  }
  touch "$EXP/PREFLIGHT_SAMPLE0_RETRIEVAL_E2E_PASSED"
fi

# Preflight can drain the one-worker schedule; restore the configured budget
# before enqueueing and claiming the full sample set.
"$PY" "$EVALCTL" scheduler configure \
  --run-store "$RUN_STORE" --run-id "$RUN_ID" \
  --max-workers "$WORKERS" \
  --queue-limit "$SCHEDULER_QUEUE_LIMIT" \
  --priority "$SCHEDULER_PRIORITY" \
  --max-attempts "$SCHEDULER_MAX_ATTEMPTS" >/dev/null
resume_scheduler_if_needed
"$PY" "$EVALCTL" scheduler enqueue \
  --run-store "$RUN_STORE" --run-id "$RUN_ID" \
  --data "$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json" \
  --samples-file "$SAMPLES_FILE" \
  --scope-org "nightly-$RUN_ID" >/dev/null

nohup "$PY" "$WORKER" \
  --run-store "$RUN_STORE" --artifact-root "$ARTIFACT_ROOT" \
  --run-id "$RUN_ID" --exp "$EXP" \
  --data "$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json" \
  --config "$EVAL_CONFIG" --run-attempt-id "$ATTEMPT_ID" \
  --method-fingerprint "$METHOD_FINGERPRINT" \
  --deployment-id "$RUNTIME_DEPLOYMENT_ID" \
  --workers "$WORKERS" --lease-seconds "$SCHEDULER_LEASE_SECONDS" \
  --answer-max-tokens "$ANSWER_MAX_TOKENS" \
  --judge-max-tokens "$JUDGE_MAX_TOKENS" \
  --llm-timeout 1800 \
  "${REUSE_ARGS[@]}" \
  >>"$EXP/runtime/scheduler_worker.log" 2>&1 &
echo $! >"$EXP/runtime/scheduler_worker.pid"
nohup "$TOOLS/finalize.sh" >>"$EXP/runtime/finalizer.nohup.log" 2>&1 &
echo $! >"$EXP/runtime/finalizer.nohup.pid"
trap - EXIT
echo "LAUNCHED commit=$COMMIT workers=$WORKERS exp=$EXP"
