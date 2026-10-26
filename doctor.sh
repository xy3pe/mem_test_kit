#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
[[ -f "$CONFIG" ]] || { echo "missing $CONFIG; run ./mem2-lme setup" >&2; exit 2; }
# shellcheck disable=SC1090
source "$CONFIG"

CACHE_ROOT=${CACHE_ROOT:-"$BASE/cache"}
HOST_CACHE_ROOT=${HOST_CACHE_ROOT:-/home/agent-memory/cache}
DOCKER_DATA_ROOT=${DOCKER_DATA_ROOT:-/home/agent-memory/storage/docker}
CONTAINERD_DATA_ROOT=${CONTAINERD_DATA_ROOT:-/home/agent-memory/storage/containerd}

failed=0
ok() { printf 'OK   %s\n' "$1"; }
bad() { printf 'FAIL %s\n' "$1"; failed=1; }
for cmd in git curl ss awk sed sha256sum crontab; do
  command -v "$cmd" >/dev/null 2>&1 && ok "$cmd" || bad "missing command: $cmd"
done
(( BASH_VERSINFO[0] >= 4 )) && ok "Bash ${BASH_VERSION}" || bad "Bash 4+ required"
[[ -x "$PYTHON_BIN" ]] && ok "python: $PYTHON_BIN" || bad "python not executable: $PYTHON_BIN"
[[ -x "$REDIS_BIN" ]] && ok "redis: $REDIS_BIN" || bad "redis not executable: $REDIS_BIN"
for key_file in "$CHAT_KEY_FILE" "$EMBED_KEY_FILE"; do
  if [[ -s "$key_file" && "$(stat -c %a "$key_file" 2>/dev/null)" == 600 ]]; then
    ok "secret file mode 600: $key_file"
  else
    bad "secret missing/empty/not mode 600: $key_file"
  fi
done
for path in "$BASE" "$CACHE_ROOT" "$HOST_CACHE_ROOT"; do
  [[ "$path" == /home/* && -d "$path" ]] && ok "home-backed path: $path" || bad "path missing or not under /home: $path"
done
if command -v docker >/dev/null 2>&1 && command -v containerd >/dev/null 2>&1; then
  docker_root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
  containerd_root=$(containerd config dump 2>/dev/null | awk -F"'" '/^root = / {print $2; exit}')
  [[ "$docker_root" == "$DOCKER_DATA_ROOT" ]] && ok "Docker data-root: $docker_root" || bad "Docker data-root is $docker_root; run ./mem2-lme storage migrate"
  [[ "$containerd_root" == "$CONTAINERD_DATA_ROOT" ]] && ok "containerd root: $containerd_root" || bad "containerd root is $containerd_root; run ./mem2-lme storage migrate"
fi
git ls-remote "$REPO_URL" "refs/heads/$REPO_BRANCH" >/dev/null 2>&1 && ok "Mem2 remote" || bad "Mem2 remote unreachable"
STATE="$BASE/nightly/state.json"
if [[ -f "$STATE" && -x "$PYTHON_BIN" ]]; then
  read -r state_deploy state_result < <(
    "$PYTHON_BIN" - "$STATE" <<'PY'
import json
import sys
from pathlib import Path

state = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print(state.get("deploy", ""), state.get("result", ""), sep="\t")
PY
  )
  identity_file="$state_result/runtime/identity.json"
  if [[ -n "$state_deploy" && -n "$state_result" && -s "$identity_file" ]] \
    && PYTHONPATH="$ROOT/template" "$PYTHON_BIN" -m evaluation.control.identity_cli verify \
      --deployment-root "$state_deploy" --identity-file "$identity_file" >/dev/null 2>&1; then
    ok "sealed deployment identity"
  else
    bad "sealed deployment identity: $state_deploy"
  fi
  if [[ -n "$state_deploy" && -n "$state_result" && -s "$identity_file" ]] \
    && PYTHONPATH="$ROOT/template" "$PYTHON_BIN" -m evaluation.control.identity_cli state-check \
      --state "$STATE" --deployment-root "$state_deploy" \
      --identity-file "$identity_file" >/dev/null 2>&1; then
    ok "run state identity"
  else
    bad "run state identity does not match sealed deployment"
  fi
else
  ok "no run state identity to verify"
fi
curl -fsS --max-time 5 "$ES_URL/_cluster/health?wait_for_status=yellow&timeout=3s" >/dev/null 2>&1 && ok "Elasticsearch" || bad "Elasticsearch: $ES_URL"
if [[ -x "$PYTHON_BIN" ]]; then
  "$PYTHON_BIN" - "$MILVUS_LOW" "$MILVUS_HIGH" "$MILVUS_EXPECTED_VERSION" <<'PY' && ok "Milvus pair" || bad "Milvus pair"
import sys
from pymilvus import MilvusClient
for uri in sys.argv[1:3]:
    version = MilvusClient(uri=uri).get_server_version()
    if version != sys.argv[3]:
        raise SystemExit(f"{uri}: expected {sys.argv[3]}, got {version}")
PY
  "$PYTHON_BIN" - <<'PY' && ok "Python imports" || bad "Python dependencies"
import elasticsearch, httpx, redis, tiktoken
from pymilvus import MilvusClient
PY
fi
for port in "$REDIS_PORT" "$BGE_PORT" "$QA_CHAT_PORT"; do
  if ss -ltnH | awk '{print $4}' | grep -qE "(^|:)${port}$"; then
    bad "port in use: $port"
  else
    ok "port free: $port"
  fi
done
(( failed == 0 )) || exit 1
echo "All checks passed."
