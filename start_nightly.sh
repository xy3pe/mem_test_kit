#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 [--workers N] [--run-date YYYYMMDD] [--label LABEL] [--skip-preflight true|false] [--samples-file PATH] [--memory-store-reuse-result PATH --memory-store-reuse-run-id ID]" >&2
}

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || { echo "missing $CONFIG; run ./mem2-lme setup" >&2; exit 2; }
set -a
# shellcheck disable=SC1090
source "$CONFIG"
set +a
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

WORKERS=${SCHEDULER_MAX_WORKERS:-32}
RUN_DATE=$(TZ="${TIMEZONE:-Asia/Shanghai}" date +%Y%m%d)
LABEL=nightly
SKIP_PREFLIGHT=false
SAMPLES_FILE=${SAMPLES_FILE:-"$ROOT/template/runtime_tools/samples_full.txt"}
MEMORY_STORE_REUSE_RESULT=${MEMORY_STORE_REUSE_RESULT:-}
MEMORY_STORE_REUSE_RUN_ID=${MEMORY_STORE_REUSE_RUN_ID:-}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --workers) WORKERS=$2; shift 2 ;;
    --run-date) RUN_DATE=$2; shift 2 ;;
    --label) LABEL=$2; shift 2 ;;
    --skip-preflight) SKIP_PREFLIGHT=$2; shift 2 ;;
    --samples-file) SAMPLES_FILE=$2; shift 2 ;;
    --memory-store-reuse-result) MEMORY_STORE_REUSE_RESULT=$2; shift 2 ;;
    --memory-store-reuse-run-id) MEMORY_STORE_REUSE_RUN_ID=$2; shift 2 ;;
    *) usage; exit 2 ;;
  esac
done
[[ "$WORKERS" =~ ^[0-9]+$ && "$RUN_DATE" =~ ^[0-9]{8}$ && "$LABEL" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
[[ "$SKIP_PREFLIGHT" == true || "$SKIP_PREFLIGHT" == false ]] || exit 2
[[ -s "$SAMPLES_FILE" ]] || { echo "missing samples file: $SAMPLES_FILE" >&2; exit 2; }
SAMPLES_SHA=$(sha256sum "$SAMPLES_FILE" | awk '{print $1}')
if [[ -n "$MEMORY_STORE_REUSE_RESULT" || -n "$MEMORY_STORE_REUSE_RUN_ID" ]]; then
  [[ -n "$MEMORY_STORE_REUSE_RESULT" && -n "$MEMORY_STORE_REUSE_RUN_ID" ]] || {
    echo "memory-store reuse result and run id must be provided together" >&2
    exit 2
  }
  [[ -d "$MEMORY_STORE_REUSE_RESULT" ]] || {
    echo "missing memory-store reuse source: $MEMORY_STORE_REUSE_RESULT" >&2
    exit 2
  }
fi
(( WORKERS >= 1 && WORKERS <= 40 )) || exit 2

REUSE_ARGS=()
if [[ -n "$MEMORY_STORE_REUSE_RESULT" ]]; then
  REUSE_ARGS=(
    --memory-store-reuse-result "$MEMORY_STORE_REUSE_RESULT"
    --memory-store-reuse-run-id "$MEMORY_STORE_REUSE_RUN_ID"
  )
fi

TEMPLATE="$ROOT/template"
STATE="$BASE/nightly/state.json"
DATASET_SOURCE=${FROZEN_S_CLEANED_DATA:-"$TEMPLATE/evaluation/benchmark/data/longmemeval_s_cleaned.json"}
EXPECTED_DATASET_SHA=${EXPECTED_S_CLEANED_SHA256:-d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442}
PY=${PYTHON_BIN:-python3}
REMOTE=$REPO_URL
BRANCH=$REPO_BRANCH
COMMIT=${FORMAL_BASE_COMMIT:-}

state_field() {
  "$PY" - "$STATE" "$1" <<'PY'
import json
import sys
from pathlib import Path

print(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")).get(sys.argv[2], ""))
PY
}

mkdir -p "$BASE/nightly" "$BASE/deploy" "$BASE/results"
exec 9>"$BASE/nightly/start.lock"
flock -n 9 || { echo "another start is in progress" >&2; exit 4; }

if [[ -n "$(git -C "$ROOT" status --porcelain --untracked-files=all)" ]]; then
  echo "formal start requires a clean kit Git worktree: $ROOT" >&2
  exit 7
fi
if [[ -f "$STATE" ]]; then
  previous_status=$(state_field status)
  if [[ "$previous_status" == running ]]; then
    echo "previous nightly state is still running: $STATE" >&2
    exit 4
  fi
fi

if [[ -z "$COMMIT" ]]; then
  COMMIT=$(git ls-remote "$REMOTE" "refs/heads/$BRANCH" | awk 'NR==1 {print $1}')
fi
[[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || exit 3
SHORT=${COMMIT:0:8}
[[ -d "$TEMPLATE/evaluation" && -d "$TEMPLATE/gateway" && -d "$TEMPLATE/runtime_tools" ]] || exit 6
[[ -f "$DATASET_SOURCE" ]] || { echo "missing frozen LongMemEval-S-cleaned: $DATASET_SOURCE" >&2; exit 6; }
DATASET_SHA=$(sha256sum "$DATASET_SOURCE" | awk '{print $1}')
[[ "$DATASET_SHA" == "$EXPECTED_DATASET_SHA" ]] || {
  echo "frozen LongMemEval-S-cleaned hash mismatch: $DATASET_SHA" >&2
  exit 6
}

STAGING=
cleanup_staging() {
  [[ -n "$STAGING" ]] && rm -rf "$STAGING"
}
trap cleanup_staging EXIT
STAGING=$(mktemp -d "$BASE/deploy/.prepare.XXXXXX")
git clone --branch "$BRANCH" --single-branch "$REMOTE" "$STAGING"
git -C "$STAGING" checkout --detach "$COMMIT"

mkdir -p "$STAGING/evaluation/benchmark/data"
cp -a "$TEMPLATE/evaluation/." "$STAGING/evaluation/"
cp "$DATASET_SOURCE" "$STAGING/evaluation/benchmark/data/longmemeval_s_cleaned.json"
if [[ -d "$TEMPLATE/bootstrap_bootstrap" ]]; then
  mkdir -p "$STAGING/bootstrap/bootstrap"
  cp -a "$TEMPLATE/bootstrap_bootstrap/." "$STAGING/bootstrap/bootstrap/"
fi
cp -a "$TEMPLATE/runtime_tools" "$STAGING/runtime_tools_nightly_lme500"
cp "$SAMPLES_FILE" "$STAGING/runtime_tools_nightly_lme500/samples_active.txt"
cp -a "$TEMPLATE/gateway" "$STAGING/gateway"
chmod +x "$STAGING/runtime_tools_nightly_lme500"/*.sh "$STAGING/runtime_tools_nightly_lme500"/*.py

[[ -z "$(git -C "$STAGING" status --short -- jiuwen_memory)" ]] || {
  echo "deployed jiuwen_memory does not match the selected SUT commit" >&2
  exit 7
}
[[ "$(sha256sum "$STAGING/evaluation/benchmark/data/longmemeval_s_cleaned.json" | awk '{print $1}')" == "$EXPECTED_DATASET_SHA" ]] || exit 7
[[ "$(sha256sum "$STAGING/runtime_tools_nightly_lme500/samples_active.txt" | awk '{print $1}')" == "$SAMPLES_SHA" ]] || exit 7

IDENTITY_STAGED="$STAGING/.release/identity.json"
PYTHONPATH="$ROOT/template" "$PY" -m evaluation.control.identity_cli build \
  --kit-root "$ROOT" \
  --deployment-root "$STAGING" \
  --sut-commit "$COMMIT" \
  --dataset-sha256 "$DATASET_SHA" \
  --sample-selection-sha256 "$SAMPLES_SHA" \
  --output "$IDENTITY_STAGED"

IFS=$'\t' read -r KIT_COMMIT SUT_COMMIT RELEASE_CONTRACT_SHA256 \
  METHOD_FINGERPRINT RUNTIME_DEPLOYMENT_ID POLICY_REVISIONS < <(
    PYTHONPATH="$ROOT/template" "$PY" -m evaluation.control.identity_cli fields \
      --identity-file "$IDENTITY_STAGED"
  )
IFS=',' read -r LLM_POLICY_REVISION EMBEDDING_POLICY_REVISION <<<"$POLICY_REVISIONS"
IFS=$'\t' read -r DECISION ACTION_RUN_ID ACTION_ATTEMPT_ID REASON < <(
  PYTHONPATH="$ROOT/template" "$PY" -m evaluation.control.identity_cli decide \
    --state "$STATE" --identity-file "$IDENTITY_STAGED"
)

case "$DECISION" in
  refuse_running)
    echo "previous nightly state is still running: $STATE" >&2
    exit 4
    ;;
  refuse_complete)
    echo "matching run is already complete: $STATE" >&2
    exit 5
    ;;
  resume)
    [[ -f "$STATE" ]] || { echo "resume state is missing: $STATE" >&2; exit 3; }
    PREVIOUS_DEPLOY=$(state_field deploy)
    PREVIOUS_RESULT=$(state_field result)
    RUN_ID=$(state_field run_id)
    ATTEMPT_ID=$(state_field attempt_id)
    RUN_DATE=$(state_field run_date)
    RUN_LABEL=$(state_field run_label)
    ATTEMPT_KIND=$(state_field attempt_kind)
    TOOLS="$PREVIOUS_DEPLOY/runtime_tools_nightly_lme500"
    IDENTITY_FILE="$PREVIOUS_DEPLOY/.release/identity.json"
    [[ -n "$PREVIOUS_DEPLOY" && -n "$PREVIOUS_RESULT" && -n "$RUN_ID" \
      && -n "$ATTEMPT_ID" && -n "$RUN_DATE" && -n "$RUN_LABEL" \
      && -n "$ATTEMPT_KIND" ]] || {
      echo "state is missing sealed run fields: $STATE" >&2
      exit 3
    }
    [[ -x "$TOOLS/launch.sh" && -s "$TOOLS/run.env" && -s "$IDENTITY_FILE" ]] || {
      echo "sealed deployment is incomplete: $PREVIOUS_DEPLOY" >&2
      exit 3
    }
    [[ -s "$PREVIOUS_RESULT/runtime/identity.json" ]] || {
      echo "sealed result identity is missing: $PREVIOUS_RESULT" >&2
      exit 3
    }
    PYTHONPATH="$ROOT/template" "$PY" -m evaluation.control.identity_cli state-check \
      --state "$STATE" --deployment-root "$PREVIOUS_DEPLOY" \
      --identity-file "$PREVIOUS_RESULT/runtime/identity.json"

    rm -rf "$STAGING"
    STAGING=
    trap - EXIT
    export RUN_DATE RUN_LABEL ATTEMPT_KIND
    nohup "$TOOLS/launch.sh" \
      --exp "$PREVIOUS_RESULT" --commit "$SUT_COMMIT" --run-date "$RUN_DATE" \
      --workers "$WORKERS" --identity-file "$IDENTITY_FILE" \
      --run-id "$RUN_ID" --attempt-id "$ATTEMPT_ID" \
      --samples-file "$TOOLS/samples_active.txt" \
      --skip-preflight "$SKIP_PREFLIGHT" --resume \
      >"$TOOLS/launch.nohup.log" 2>&1 &
    echo $! >"$TOOLS/launch.pid"
    echo "RESUMED kit=$KIT_COMMIT sut=$SUT_COMMIT method=$METHOD_FINGERPRINT deployment=$RUNTIME_DEPLOYMENT_ID llm_policy=$LLM_POLICY_REVISION embedding_policy=$EMBEDDING_POLICY_REVISION deploy=$PREVIOUS_DEPLOY result=$PREVIOUS_RESULT workers=$WORKERS skip_preflight=$SKIP_PREFLIGHT"
    exit 0
    ;;
  new_attempt)
    [[ -f "$STATE" ]] || { echo "new-attempt state is missing: $STATE" >&2; exit 3; }
    RUN_ID=$ACTION_RUN_ID
    ATTEMPT_ID=$ACTION_ATTEMPT_ID
    RUN_DATE=$(state_field run_date)
    RUN_LABEL=$(state_field run_label)
    ATTEMPT_KIND=new_attempt
    [[ -n "$RUN_ID" && -n "$RUN_DATE" && -n "$RUN_LABEL" ]] || {
      echo "state is missing run identity fields: $STATE" >&2
      exit 3
    }
    RESULT="$BASE/results/${RUN_ID}_a${ATTEMPT_ID}"
    DEPLOY="$BASE/deploy/mem2-official-${SHORT}-lme-${RUN_ID}-a${ATTEMPT_ID}"
    ;;
  new_run)
    ATTEMPT_KIND=new_run
    ATTEMPT_ID=1
    RUN_LABEL=$LABEL
    revision=1
    while [[ -e "$BASE/results/${RUN_DATE}_${LABEL}_r${revision}" \
      || -e "$BASE/deploy/mem2-official-${SHORT}-lme-${RUN_DATE}_${LABEL}_r${revision}" ]]; do
      revision=$((revision + 1))
    done
    RUN_ID="${RUN_DATE}_${LABEL}_r${revision}"
    RESULT="$BASE/results/$RUN_ID"
    DEPLOY="$BASE/deploy/mem2-official-${SHORT}-lme-${RUN_DATE}_${LABEL}_r${revision}"
    ;;
  *)
    echo "unknown identity decision: $DECISION ($REASON)" >&2
    exit 3
    ;;
esac

[[ ! -e "$RESULT" && ! -e "$DEPLOY" ]] || {
  echo "fresh deploy/result path already exists: $DEPLOY $RESULT" >&2
  exit 5
}
mv "$STAGING" "$DEPLOY"
STAGING=
trap - EXIT
IDENTITY_FILE="$DEPLOY/.release/identity.json"
export RUN_DATE RUN_LABEL ATTEMPT_KIND
nohup "$DEPLOY/runtime_tools_nightly_lme500/launch.sh" \
  --exp "$RESULT" --commit "$SUT_COMMIT" --run-date "$RUN_DATE" \
  --workers "$WORKERS" --identity-file "$IDENTITY_FILE" \
  --run-id "$RUN_ID" --attempt-id "$ATTEMPT_ID" \
  --samples-file "$DEPLOY/runtime_tools_nightly_lme500/samples_active.txt" \
  "${REUSE_ARGS[@]}" \
  --skip-preflight "$SKIP_PREFLIGHT" \
  >"$DEPLOY/runtime_tools_nightly_lme500/launch.nohup.log" 2>&1 &
echo $! >"$DEPLOY/runtime_tools_nightly_lme500/launch.pid"
echo "STARTED action=$DECISION kit=$KIT_COMMIT sut=$SUT_COMMIT method=$METHOD_FINGERPRINT deployment=$RUNTIME_DEPLOYMENT_ID llm_policy=$LLM_POLICY_REVISION embedding_policy=$EMBEDDING_POLICY_REVISION run=$RUN_ID attempt=$ATTEMPT_ID deploy=$DEPLOY result=$RESULT workers=$WORKERS skip_preflight=$SKIP_PREFLIGHT"
