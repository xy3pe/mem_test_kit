#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG="$ROOT/config.env"

ask() {
  local prompt=$1 default=$2 value
  read -r -p "$prompt [$default]: " value
  printf '%s' "${value:-$default}"
}

BASE=$(ask "Work directory" "$ROOT/work")
CACHE_ROOT=$(ask "Benchmark cache directory" "/home/agent-memory/cache/mem2-lme")
HOST_CACHE_ROOT=$(ask "Host root-cache directory" "/home/agent-memory/cache")
DOCKER_DATA_ROOT=$(ask "Docker data directory" "/home/agent-memory/storage/docker")
CONTAINERD_DATA_ROOT=$(ask "containerd data directory" "/home/agent-memory/storage/containerd")
SCHEDULER_MAX_WORKERS=$(ask "Default scheduler workers (1..32)" "32")
[[ "$SCHEDULER_MAX_WORKERS" =~ ^[0-9]+$ ]] && (( SCHEDULER_MAX_WORKERS >= 1 && SCHEDULER_MAX_WORKERS <= 32 )) || {
  echo "invalid scheduler worker count" >&2; exit 2;
}
TIMEZONE=$(ask "Timezone" "Asia/Shanghai")
NIGHTLY_START_TIME=$(ask "Daily run start time (HH:MM)" "23:00")
MORNING_REPORT_TIME=$(ask "Daily report time (HH:MM)" "07:00")
for time_value in "$NIGHTLY_START_TIME" "$MORNING_REPORT_TIME"; do
  [[ "$time_value" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || {
    echo "invalid daily time: $time_value" >&2; exit 2;
  }
done
REPO_URL=$(ask "Mem2 repository URL" "https://gitcode.com/openJiuwen/agent-memory.git")
REPO_BRANCH=$(ask "Mem2 branch" "mem2.0")
PYTHON_CMD=$(ask "Python 3.11+ executable" "python3")
REDIS_BIN=$(ask "redis-server executable" "$(command -v redis-server || printf /usr/bin/redis-server)")
CHAT_UPSTREAM_URL=$(ask "OpenAI-compatible LLM base URL" "http://113.46.219.251:8080/v1")
CHAT_MODEL=$(ask "Construction/retrieval model name" "Qwen3.8-Flash")
CHAT_CANONICAL_MODEL_ID=$(ask "Cache canonical chat model ID" "qwen3.8-flash")
ANSWER_JUDGE_MODEL=$(ask "Answer/Judge model name" "GLM-5.2")
EMBED_UPSTREAM_URL=$(ask "Embedding endpoint" "https://api.siliconflow.cn/v1/embeddings")
EMBED_MODEL=$(ask "Embedding model name" "BAAI/bge-m3")
EMBED_DIMENSION=$(ask "Embedding dimension" "1024")
ES_URL=$(ask "Elasticsearch URL" "http://127.0.0.1:19200")
MILVUS_LOW=$(ask "Milvus URI for lower shards" "http://127.0.0.1:19539")
MILVUS_HIGH=$(ask "Milvus URI for upper shards" "http://127.0.0.1:19540")

mkdir -p "$BASE/secrets" "$BASE/nightly" "$BASE/deploy" "$BASE/results" \
  "$CACHE_ROOT/xdg" "$CACHE_ROOT/pip" "$CACHE_ROOT/uv" "$CACHE_ROOT/huggingface"
CHAT_KEY_FILE="$BASE/secrets/chat_api_keys.txt"
EMBED_KEY_FILE="$BASE/secrets/embed_api_key.txt"
GITCODE_TOKEN_FILE="$BASE/secrets/gitcode_token.txt"

echo "Enter one or more LLM API keys. Press Enter on an empty line to finish."
: >"$CHAT_KEY_FILE"
while true; do
  read -r -s -p "LLM key: " key; echo
  [[ -n "$key" ]] || break
  printf '%s\n' "$key" >>"$CHAT_KEY_FILE"
done
[[ -s "$CHAT_KEY_FILE" ]] || { echo "at least one LLM key is required" >&2; exit 3; }
read -r -s -p "Embedding API key: " embed_key; echo
[[ -n "$embed_key" ]] || { echo "embedding key is required" >&2; exit 3; }
printf '%s\n' "$embed_key" >"$EMBED_KEY_FILE"
chmod 600 "$CHAT_KEY_FILE" "$EMBED_KEY_FILE"

AUTO_PUBLISH_RESULTS=$(ask "Auto-publish strict-complete results to GitCode (0/1)" "0")
[[ "$AUTO_PUBLISH_RESULTS" == 0 || "$AUTO_PUBLISH_RESULTS" == 1 ]] || exit 3
if [[ "$AUTO_PUBLISH_RESULTS" == 1 ]]; then
  read -r -s -p "GitCode personal access token: " gitcode_token; echo
  [[ -n "$gitcode_token" ]] || { echo "GitCode token is required" >&2; exit 3; }
  printf '%s\n' "$gitcode_token" >"$GITCODE_TOKEN_FILE"
  chmod 600 "$GITCODE_TOKEN_FILE"
fi

PYTHON_BIN="$BASE/.venv/bin/python"
cat >"$CONFIG" <<EOF
BASE=$(printf '%q' "$BASE")
CACHE_ROOT=$(printf '%q' "$CACHE_ROOT")
HOST_CACHE_ROOT=$(printf '%q' "$HOST_CACHE_ROOT")
DOCKER_DATA_ROOT=$(printf '%q' "$DOCKER_DATA_ROOT")
CONTAINERD_DATA_ROOT=$(printf '%q' "$CONTAINERD_DATA_ROOT")
SCHEDULER_MAX_WORKERS=$(printf '%q' "$SCHEDULER_MAX_WORKERS")
TIMEZONE=$(printf '%q' "$TIMEZONE")
NIGHTLY_START_TIME=$(printf '%q' "$NIGHTLY_START_TIME")
MORNING_REPORT_TIME=$(printf '%q' "$MORNING_REPORT_TIME")
REPO_URL=$(printf '%q' "$REPO_URL")
REPO_BRANCH=$(printf '%q' "$REPO_BRANCH")
PYTHON_BIN=$(printf '%q' "$PYTHON_BIN")
REDIS_BIN=$(printf '%q' "$REDIS_BIN")
REDIS_DATA_DIR=$(printf '%q' "$CACHE_ROOT/memory-store/redis-aof")
REDIS_APPENDONLY=yes
MEMORY_STORE_ROOTS=$(printf '%q' "$BASE/results")
FORMAL_BASE_COMMIT=c64e5644d582cde3381e38c44f1268151c6d9146
CHAT_UPSTREAM_URL=$(printf '%q' "$CHAT_UPSTREAM_URL")
CHAT_KEY_FILE=$(printf '%q' "$CHAT_KEY_FILE")
CHAT_MODEL=$(printf '%q' "$CHAT_MODEL")
CHAT_CANONICAL_MODEL_ID=$(printf '%q' "$CHAT_CANONICAL_MODEL_ID")
ANSWER_JUDGE_MODEL=$(printf '%q' "$ANSWER_JUDGE_MODEL")
EXTRACT_REASONING_EFFORT=
EXTRACT_THINKING_ENABLED=false
ANSWER_JUDGE_REASONING_EFFORT=
ANSWER_JUDGE_THINKING_ENABLED=false
CHAT_TOKEN_LIMIT_ENABLED=false
LLM_CACHE_MODE=read-write
LLM_CACHE_PATH=/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3
LLM_CACHE_READER_CONNECTIONS=2
LLM_CACHE_WRITER_QUEUE_SIZE=2048
LLM_CACHE_ZLIB_LEVEL=3
LLM_CACHE_BUSY_TIMEOUT_MS=5000
LLM_CACHE_WRITE_WAIT_SECONDS=5
EMBED_UPSTREAM_URL=$(printf '%q' "$EMBED_UPSTREAM_URL")
EMBED_KEY_FILE=$(printf '%q' "$EMBED_KEY_FILE")
EMBED_MODEL=$(printf '%q' "$EMBED_MODEL")
EMBED_DIMENSION=$(printf '%q' "$EMBED_DIMENSION")
ES_URL=$(printf '%q' "$ES_URL")
MILVUS_LOW=$(printf '%q' "$MILVUS_LOW")
MILVUS_HIGH=$(printf '%q' "$MILVUS_HIGH")
MILVUS_EXPECTED_VERSION=v2.4.13
REDIS_PORT=16483
BGE_PORT=18937
QA_CHAT_PORT=18939
MEMORY_SUT_PORT=18950
MEMORY_SUT_REQUEST_TIMEOUT_SECONDS=300
MEMORY_SUT_BUILD_TIMEOUT_SECONDS=43200
MEMORY_SUT_MAX_UPSTREAM_CONCURRENCY=20
CHAT_CONCURRENCY=20
CHAT_MAX_INFLIGHT_PER_KEY=10
CHAT_RPM_LIMIT=60
CHAT_RATE_LIMIT_COOLDOWN_SECONDS=60
CHAT_QUOTA_RESET_TIME=00:00
CHAT_QUOTA_RESET_TIMEZONE=Asia/Shanghai
CHAT_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS=3600
SCHEDULER_QUEUE_LIMIT=2048
SCHEDULER_LEASE_SECONDS=43200
SCHEDULER_MAX_ATTEMPTS=2
SCHEDULER_PRIORITY=100
CAMPAIGN_MAX_ACTIVE_RUNS=4
CAMPAIGN_TOTAL_WORKERS=32
BGE_CONCURRENCY=128
BGE_MAX_INFLIGHT_PER_KEY=128
BGE_RPM_LIMIT=2000
BGE_TPM_LIMIT=500000
BGE_RATE_LIMIT_SCOPE=per_token
BGE_RATE_LIMIT_COOLDOWN_SECONDS=30
ANSWER_MAX_TOKENS=16384
JUDGE_MAX_TOKENS=16384
AUTO_PUBLISH_RESULTS=$(printf '%q' "$AUTO_PUBLISH_RESULTS")
RESULTS_REPO_URL=https://gitcode.com/fsw0226/agent-memory.git
RESULTS_REPO_BRANCH=LongMemEval-results-20260812
RESULTS_REPO_DIR=$(printf '%q' "$BASE/results-gitcode")
RESULTS_REPO_SUBDIR=longmemeval/runs
GITCODE_USERNAME=fsw0226
GITCODE_TOKEN_FILE=$(printf '%q' "$GITCODE_TOKEN_FILE")
RESULTS_GIT_USER_NAME=fsw0226
RESULTS_GIT_USER_EMAIL=fsw0226@users.noreply.gitcode.com
RESULTS_PUSH_ATTEMPTS=3
EOF
chmod 600 "$CONFIG"

export XDG_CACHE_HOME="$CACHE_ROOT/xdg"
export PIP_CACHE_DIR="$CACHE_ROOT/pip"
export UV_CACHE_DIR="$CACHE_ROOT/uv"
export HF_HOME="$CACHE_ROOT/huggingface"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Creating Python environment in $BASE/.venv ..."
  "$PYTHON_CMD" -m venv "$BASE/.venv"
  "$PYTHON_BIN" -m pip install --upgrade pip wheel
fi
bootstrap="$BASE/bootstrap-src"
if [[ ! -d "$bootstrap/.git" ]]; then
  git clone --branch "$REPO_BRANCH" --single-branch "$REPO_URL" "$bootstrap"
else
  git -C "$bootstrap" fetch origin "$REPO_BRANCH"
  git -C "$bootstrap" checkout -B "$REPO_BRANCH" "origin/$REPO_BRANCH"
fi
"$PYTHON_BIN" -m pip install -e "$bootstrap"
"$PYTHON_BIN" -m pip install \
  'setuptools<81' \
  'pymilvus==2.4.13' 'redis>=5,<6' 'elasticsearch>=8,<9' \
  'httpx>=0.27' 'fastapi>=0.115' 'uvicorn>=0.30' 'tiktoken>=0.7' \
  'openai>=1.50' 'pyyaml>=6' 'pyarrow==23.0.1'

chmod +x "$ROOT"/*.sh "$ROOT/mem2-lme" "$ROOT/template/runtime_tools"/*.sh "$ROOT/template/runtime_tools"/*.py
echo "For a host using Docker, run once as root: ./mem2-lme storage migrate"
echo "Setup complete. Running doctor..."
exec "$ROOT/doctor.sh"
