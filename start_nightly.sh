#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 [--num-shards N] [--run-date YYYYMMDD] [--label LABEL]" >&2
}

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || { echo "missing $CONFIG; run ./mem2-lme setup" >&2; exit 2; }
# shellcheck disable=SC1090
source "$CONFIG"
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
while [[ $# -gt 0 ]]; do
  case "$1" in
    --num-shards) NUM_SHARDS=$2; shift 2 ;;
    --run-date) RUN_DATE=$2; shift 2 ;;
    --label) LABEL=$2; shift 2 ;;
    *) usage; exit 2 ;;
  esac
done
[[ "$NUM_SHARDS" =~ ^[0-9]+$ && "$RUN_DATE" =~ ^[0-9]{8}$ && "$LABEL" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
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
# Keep result directories short and sortable: date first, then the caller label.
# The full protocol/commit still lives in the run manifest and state.json.
RESULT="$BASE/results/${RUN_DATE}_${LABEL}_r1"

if [[ -f "$STATE" ]]; then
  status=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status", ""))' "$STATE")
  if [[ "$status" == running ]]; then
    echo "previous nightly state is still running: $STATE" >&2
    exit 4
  fi
fi
[[ ! -e "$DEPLOY" && ! -e "$RESULT" ]] || { echo "fresh deploy/result path already exists" >&2; exit 5; }
[[ -d "$TEMPLATE/evaluation" && -d "$TEMPLATE/runtime_tools" ]] || exit 6
[[ -f "$DATASET_SOURCE" ]] || { echo "missing frozen LongMemEval-S-cleaned: $DATASET_SOURCE" >&2; exit 6; }
DATASET_SHA=$(sha256sum "$DATASET_SOURCE" | awk '{print $1}')
[[ "$DATASET_SHA" == "$EXPECTED_DATASET_SHA" ]] || {
  echo "frozen LongMemEval-S-cleaned hash mismatch: $DATASET_SHA" >&2
  exit 6
}

git clone --branch "$BRANCH" --single-branch "$REMOTE" "$DEPLOY"
git -C "$DEPLOY" checkout --detach "$COMMIT"
cp -a "$TEMPLATE/evaluation/." "$DEPLOY/evaluation/"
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
  >"$DEPLOY/runtime_tools_nightly_lme500/launch.nohup.log" 2>&1 &
echo $! >"$DEPLOY/runtime_tools_nightly_lme500/launch.pid"
echo "STARTED commit=$COMMIT deploy=$DEPLOY result=$RESULT num_shards=$NUM_SHARDS"
