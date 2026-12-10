#!/usr/bin/env bash
# Immutable single-directory release script with health-check verification and auto-rollback.
set -euo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-/home/agent-memory/daily-bench/current}"
TARGET_REF="${1:-origin/master}"
SERVICE_NAME="${SERVICE_NAME:-mem2-eval-workbench.service}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8744/healthz}"
READY_URL="${READY_URL:-http://127.0.0.1:8744/readyz}"
PROBE_RETRIES="${PROBE_RETRIES:-15}"

if [[ ! -d "$DEPLOY_DIR/.git" ]]; then
  echo "ERROR: $DEPLOY_DIR is not a git repository" >&2
  exit 2
fi

cd "$DEPLOY_DIR"
if [[ -n "$(git status --porcelain)" ]]; then
  echo "ERROR: dirty working tree in $DEPLOY_DIR; refusing immutable release" >&2
  exit 2
fi

PREV_COMMIT="$(git rev-parse HEAD)"
echo "Current commit: $PREV_COMMIT"
git fetch --prune origin
TARGET_COMMIT="$(git rev-parse "$TARGET_REF")"
echo "Releasing commit: $TARGET_COMMIT ($TARGET_REF)"

rollback() {
  echo "Rolling back to $PREV_COMMIT..." >&2
  git checkout --detach "$PREV_COMMIT"
  uv sync --frozen --no-dev || true
  systemctl restart "$SERVICE_NAME" || true
  exit 1
}

git checkout --detach "$TARGET_COMMIT"
if ! uv sync --frozen --no-dev; then
  rollback
fi

systemctl restart "$SERVICE_NAME"

for ((i = 1; i <= PROBE_RETRIES; i++)); do
  if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null \
    && curl -fsS --max-time 3 "$READY_URL" >/dev/null; then
    echo "Release verified healthy at commit $TARGET_COMMIT"
    exit 0
  fi
  sleep 2
done

echo "ERROR: health/ready probe failed after restarting $SERVICE_NAME" >&2
rollback
