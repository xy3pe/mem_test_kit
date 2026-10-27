#!/usr/bin/env bash
set -euo pipefail

TOOLS=$(cd "$(dirname "$0")" && pwd)
# shellcheck disable=SC1091
source "$TOOLS/run.env"

DATA="$REPO/evaluation/benchmark/data/longmemeval_s_cleaned.json"
SAMPLES=${SAMPLES_FILE:-"$TOOLS/samples_active.txt"}
RUN_STORE=${RUN_STORE:-"$EXP/runtime/run_store.sqlite3"}
ARTIFACT_ROOT=${ARTIFACT_ROOT:-"$EXP/artifacts"}
WORKERS=${WORKERS:-${SCHEDULER_MAX_WORKERS:-0}}
LLM_METRICS_URL=${LLM_METRICS_URL:-"http://127.0.0.1:${QA_CHAT_PORT}/metrics"}
LLM_METRICS_TOKEN=${LLM_METRICS_TOKEN:-mem2-qa}
EMBEDDING_METRICS_URL=${EMBEDDING_METRICS_URL:-"http://127.0.0.1:${BGE_PORT}/metrics"}
EMBEDDING_METRICS_TOKEN=${EMBEDDING_METRICS_TOKEN:-mem2-local}

args=(
  scheduler finalize
  --run-store "$RUN_STORE"
  --artifact-root "$ARTIFACT_ROOT"
  --run-id "$RUN_ID"
  --expected-samples "$SAMPLES"
  --experiment-root "$EXP"
  --dataset "$DATA"
  --state "$STATE"
  --commit "$COMMIT"
  --deployment "$REPO"
  --workers "$WORKERS"
  --llm-metrics-url "$LLM_METRICS_URL"
  --llm-metrics-token "$LLM_METRICS_TOKEN"
  --embedding-metrics-url "$EMBEDDING_METRICS_URL"
  --embedding-metrics-token "$EMBEDDING_METRICS_TOKEN"
  --required-cache-mode "${LLM_CACHE_MODE:-bypass}"
)

if [[ "${AUTO_PUBLISH_RESULTS:-0}" == 1 ]]; then
  args+=(--auto-publish --publish-script "$TOOLS/publish_completed_result.sh")
fi

export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" -m evaluation.scripts.evalctl "${args[@]}"
