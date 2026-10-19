#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 [--num-shards N] [--run-date YYYYMMDD] [--label LABEL] [--skip-preflight true|false]" >&2
}

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || { echo "missing $CONFIG; run ./mem2-lme setup" >&2; exit 2; }
# shellcheck disable=SC1090
source "$CONFIG"
[[ "$CHAT_TOKEN_LIMIT_ENABLED" == true || "$CHAT_TOKEN_LIMIT_ENABLED" == false ]] || {
  echo "CHAT_TOKEN_LIMIT_ENABLED must be true or false" >&2
  exit 2
}
export MEM2_LME_CONFIG="$CONFIG"

CACHE_ROOT=${CACHE_ROOT:-"$BASE/cache"}
export XDG_CACHE_HOME="$CACHE_ROOT/xdg"
export PIP_CACHE_DIR="$CACHE_ROOT/pip"
export UV_CACHE_DIR="$CACHE_ROOT/uv"
export HF_HOME="$CACHE_ROOT/huggingface"
mkdir -p "$XDG_CACHE_HOME" "$PIP_CACHE_DIR" "$UV_CACHE_DIR" "$HF_HOME"

NUM_SHARDS=${DEFAULT_SHARDS:-20}
RUN_DATE=$(TZ="${TIMEZONE:-Asia/Shanghai}" date +%Y%m%d)
LABEL=nightly
SKIP_PREFLIGHT=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --num-shards) NUM_SHARDS=$2; shift 2 ;;
    --run-date) RUN_DATE=$2; shift 2 ;;
    --label) LABEL=$2; shift 2 ;;
    --skip-preflight) SKIP_PREFLIGHT=$2; shift 2 ;;
    *) usage; exit 2 ;;
  esac
done
[[ "$NUM_SHARDS" =~ ^[0-9]+$ && "$RUN_DATE" =~ ^[0-9]{8}$ && "$LABEL" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
[[ "$SKIP_PREFLIGHT" == true || "$SKIP_PREFLIGHT" == false ]] || exit 2
(( NUM_SHARDS >= 1 && NUM_SHARDS <= 32 )) || exit 2

TEMPLATE="$ROOT/template"
STATE="$BASE/nightly/state.json"
DATASET_SOURCE=${FROZEN_S_CLEANED_DATA:-"$TEMPLATE/evaluation/benchmark/data/longmemeval_s_cleaned.json"}
EXPECTED_DATASET_SHA=${EXPECTED_S_CLEANED_SHA256:-d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442}
REMOTE=$REPO_URL
BRANCH=$REPO_BRANCH
COMMIT=${FORMAL_BASE_COMMIT:-}
if [[ -z "$COMMIT" ]]; then
  COMMIT=$(git ls-remote "$REMOTE" "refs/heads/$BRANCH" | awk 'NR==1 {print $1}')
fi
[[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || exit 3
SHORT=${COMMIT:0:8}
DEPLOY="$BASE/deploy/mem2-official-${SHORT}-lme-${LABEL}-${RUN_DATE}"
RESULT="$BASE/results/${RUN_DATE}_${LABEL}_r1"
mkdir -p "$BASE/nightly"
exec 9>"$BASE/nightly/start.lock"
flock -n 9 || { echo "another start is in progress" >&2; exit 4; }
METHOD_CODE_SHA=$(
  cd "$ROOT"
  git ls-files -z -- template/evaluation |
    sort -z | xargs -0 sha256sum | sha256sum | awk '{print $1}'
)
RUN_FINGERPRINT=$(
  printf '%s\0' \
    "$COMMIT" "$METHOD_CODE_SHA" "$EXPECTED_DATASET_SHA" \
    "$CHAT_UPSTREAM_URL" "$CHAT_MODEL" "$EXTRACT_REASONING_EFFORT" \
    "$ANSWER_JUDGE_REASONING_EFFORT" "$CHAT_TOKEN_LIMIT_ENABLED" \
    "$EMBED_UPSTREAM_URL" "$EMBED_MODEL" "$EMBED_DIMENSION" \
    "$ES_URL" "$MILVUS_LOW" "$MILVUS_HIGH" "$MILVUS_EXPECTED_VERSION" \
    "$SAMPLE_ATTEMPTS" "$RECOVERY_ROUNDS" \
    "$ANSWER_MAX_TOKENS" "$JUDGE_MAX_TOKENS" |
    sha256sum | awk '{print $1}'
)
export RUN_FINGERPRINT
[[ -d "$TEMPLATE/evaluation" && -d "$TEMPLATE/runtime_tools" ]] || exit 6
[[ -f "$DATASET_SOURCE" ]] || { echo "missing frozen LongMemEval-S-cleaned: $DATASET_SOURCE" >&2; exit 6; }
DATASET_SHA=$(sha256sum "$DATASET_SOURCE" | awk '{print $1}')
[[ "$DATASET_SHA" == "$EXPECTED_DATASET_SHA" ]] || {
  echo "frozen LongMemEval-S-cleaned hash mismatch: $DATASET_SHA" >&2
  exit 6
}

if [[ -f "$STATE" ]]; then
  state_json=$(python3 - "$STATE" <<'PY'
import json
import sys
from pathlib import Path
print(json.dumps(json.loads(Path(sys.argv[1]).read_text())))
PY
)
  status=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("status", ""))' "$state_json")
  if [[ "$status" == running ]]; then
    echo "previous nightly state is still running: $STATE" >&2
    exit 4
  fi
  previous_fingerprint=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("run_fingerprint", ""))' "$state_json")
  previous_commit=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("commit", ""))' "$state_json")
  if [[ "$status" == failed && "$previous_fingerprint" == "$RUN_FINGERPRINT" && "$previous_commit" == "$COMMIT" ]]; then
    previous_deploy=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("deploy", ""))' "$state_json")
    previous_result=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("result", ""))' "$state_json")
    if [[ -n "$previous_deploy" && -n "$previous_result" \
      && -x "$previous_deploy/runtime_tools_nightly_lme500/launch.sh" \
      && -s "$previous_deploy/runtime_tools_nightly_lme500/run.env" \
      && -d "$previous_result" ]]; then
      DEPLOY=$previous_deploy
      RESULT=$previous_result
      RUN_DATE=$(sed -n "s/^RUN_DATE='\\([^']*\\)'$/\\1/p" "$previous_deploy/runtime_tools_nightly_lme500/run.env")
      echo "Resuming matching failed run: $RESULT"
      nohup "$DEPLOY/runtime_tools_nightly_lme500/launch.sh" \
        --exp "$RESULT" --commit "$COMMIT" --run-date "$RUN_DATE" \
        --num-shards "$NUM_SHARDS" --resume --fingerprint "$RUN_FINGERPRINT" \
        --skip-preflight "$SKIP_PREFLIGHT" \
        >"$DEPLOY/runtime_tools_nightly_lme500/launch.nohup.log" 2>&1 &
      echo $! >"$DEPLOY/runtime_tools_nightly_lme500/launch.pid"
      echo "RESUMED commit=$COMMIT deploy=$DEPLOY result=$RESULT num_shards=$NUM_SHARDS skip_preflight=$SKIP_PREFLIGHT"
      exit 0
    fi
  fi
fi
if [[ -e "$DEPLOY" || -e "$RESULT" ]]; then
  if [[ "${status:-}" != failed ]]; then
    echo "fresh deploy/result path already exists" >&2
    exit 5
  fi
  revision=2
  while [[ -e "${DEPLOY}-r${revision}" || -e "$BASE/results/${RUN_DATE}_${LABEL}_r${revision}" ]]; do
    revision=$((revision + 1))
  done
  DEPLOY="${DEPLOY}-r${revision}"
  RESULT="$BASE/results/${RUN_DATE}_${LABEL}_r${revision}"
fi
git clone --branch "$BRANCH" --single-branch "$REMOTE" "$DEPLOY"
git -C "$DEPLOY" checkout --detach "$COMMIT"
cp -a "$TEMPLATE/evaluation/." "$DEPLOY/evaluation/"
mkdir -p "$DEPLOY/evaluation/benchmark/data"
cp "$DATASET_SOURCE" "$DEPLOY/evaluation/benchmark/data/longmemeval_s_cleaned.json"
if [[ -d "$TEMPLATE/bootstrap_bootstrap" ]]; then
  mkdir -p "$DEPLOY/bootstrap/bootstrap"
  cp -a "$TEMPLATE/bootstrap_bootstrap/." "$DEPLOY/bootstrap/bootstrap/"
fi
cp -a "$TEMPLATE/runtime_tools" "$DEPLOY/runtime_tools_nightly_lme500"
chmod +x "$DEPLOY/runtime_tools_nightly_lme500"/*.sh "$DEPLOY/runtime_tools_nightly_lme500"/*.py

[[ -z "$(git -C "$DEPLOY" status --short -- jiuwen_memory)" ]] || exit 7
[[ "$(sha256sum "$DEPLOY/evaluation/benchmark/data/longmemeval_s_cleaned.json" | awk '{print $1}')" == "$EXPECTED_DATASET_SHA" ]] || exit 7
nohup "$DEPLOY/runtime_tools_nightly_lme500/launch.sh" \
  --exp "$RESULT" --commit "$COMMIT" --run-date "$RUN_DATE" --num-shards "$NUM_SHARDS" \
  --skip-preflight "$SKIP_PREFLIGHT" \
  --fingerprint "$RUN_FINGERPRINT" \
  >"$DEPLOY/runtime_tools_nightly_lme500/launch.nohup.log" 2>&1 &
echo $! >"$DEPLOY/runtime_tools_nightly_lme500/launch.pid"
echo "STARTED commit=$COMMIT deploy=$DEPLOY result=$RESULT num_shards=$NUM_SHARDS skip_preflight=$SKIP_PREFLIGHT"
