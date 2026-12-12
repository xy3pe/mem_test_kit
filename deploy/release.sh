#!/usr/bin/env bash
# Immutable symlink release script with health-check verification and auto-rollback.
set -euo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-/home/agent-memory/daily-bench/current}"
TARGET_REF="${1:-origin/master}"
SERVICE_NAME="${SERVICE_NAME:-mem-eval-workbench.service}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8744/healthz}"
READY_URL="${READY_URL:-http://127.0.0.1:8744/readyz}"
PROBE_RETRIES="${PROBE_RETRIES:-15}"

if [[ ! -L "$DEPLOY_DIR" || ! -d "$DEPLOY_DIR" ]]; then
  echo "DEPLOY_DIR must be a current symlink to an existing release" >&2
  exit 2
fi
ROOT="$(cd "$(dirname "$DEPLOY_DIR")" && pwd -P)"
DEPLOY_DIR="$ROOT/$(basename "$DEPLOY_DIR")"
exec 9>"$ROOT/.release.lock"
flock -n 9 || { echo "Another release is in progress" >&2; exit 2; }
PREVIOUS="$(cd "$DEPLOY_DIR" && pwd -P)"
SOURCE="${SOURCE_REPO:-$PREVIOUS}"
if [[ -n "$(git -C "$SOURCE" status --porcelain)" ]]; then
  echo "Source tree is dirty, refusing release" >&2
  exit 2
fi
git -C "$SOURCE" fetch --prune origin
COMMIT="$(git -C "$SOURCE" rev-parse --verify --end-of-options "${TARGET_REF}^{commit}")"
mkdir -p "$ROOT/releases"
RELEASE="$(mktemp -d "$ROOT/releases/${COMMIT:0:12}.XXXXXXXX")"
git -C "$SOURCE" worktree add --detach "$RELEASE" "$COMMIT"
(
  cd "$RELEASE"
  UV_PROJECT_ENVIRONMENT="$RELEASE/.venv" uv sync --frozen --no-dev --python 3.11
  .venv/bin/python -c 'import mem_eval_workbench.server'
  test -x .venv/bin/mem-workbench
)
activate() {
  local target="$1"
  ln -s "$target" "$ROOT/.current.$$"
  mv -Tf "$ROOT/.current.$$" "$DEPLOY_DIR"
}

verify_service() {
  local i
  for ((i = 1; i <= PROBE_RETRIES; i++)); do
    if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null       && curl -fsS --max-time 3 "$READY_URL" >/dev/null; then
      return 0
    fi
    sleep 2
  done
  return 1
}

activate "$RELEASE"
if systemctl restart "$SERVICE_NAME" && verify_service; then
  echo "Verified $COMMIT. Retaining previous release at $PREVIOUS"
  exit 0
fi
echo "Restart or readiness failed, rolling back to $PREVIOUS" >&2
activate "$PREVIOUS"
if ! systemctl restart "$SERVICE_NAME" || ! verify_service; then
  echo "Rollback readiness failed. Check service logs." >&2
fi
exit 1
