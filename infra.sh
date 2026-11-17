#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
if [[ -f "$CONFIG" ]]; then
  # shellcheck disable=SC1090
  source "$CONFIG"
fi
compose="$ROOT/infra/docker-compose.yml"
data_root=${INFRA_DATA_ROOT:-"${BASE:-$ROOT/work}/infra-data"}
export INFRA_DATA_ROOT="$data_root"
export COMPOSE_PROJECT_NAME="${INFRA_PROJECT_NAME:-infra}"
export INFRA_ES_PORT="${INFRA_ES_PORT:-19200}"
export INFRA_MILVUS_LOW_PORT="${INFRA_MILVUS_LOW_PORT:-19539}"
export INFRA_MILVUS_HIGH_PORT="${INFRA_MILVUS_HIGH_PORT:-19540}"
action=${1:-status}

command -v docker >/dev/null 2>&1 || {
  echo "docker is required for the bundled infrastructure stack" >&2
  exit 2
}
command -v curl >/dev/null 2>&1 || {
  echo "curl is required for Elasticsearch configuration" >&2
  exit 2
}
docker compose version >/dev/null 2>&1 || {
  echo "Docker Compose v2 ('docker compose') is required" >&2
  exit 2
}

case "$action" in
  up)
    mkdir -p \
      "$data_root/elasticsearch" \
      "$data_root/etcd-low" "$data_root/minio-low" \
      "$data_root/etcd-high" "$data_root/minio-high"
    # Container images use different non-root UIDs. Services are loopback-only;
    # keep their bind-mounted data writable without changing host users.
    chmod 0777 "$data_root" "$data_root"/*
    docker compose -f "$compose" up -d
    es_url=${INFRA_ES_URL:-http://127.0.0.1:$INFRA_ES_PORT}
    ready=0
    for _ in $(seq 1 120); do
      if curl -fsS "$es_url/_cluster/health?wait_for_status=yellow&timeout=2s" >/dev/null 2>&1; then
        ready=1
        break
      fi
      sleep 1
    done
    [[ "$ready" == 1 ]] || { echo "Elasticsearch did not become ready: $es_url" >&2; exit 6; }
    curl -fsS -X PUT "$es_url/_index_template/mem2-evaluation-no-replicas" \
      -H 'Content-Type: application/json' \
      --data-binary @"$ROOT/infra/elasticsearch-index-template.json" >/dev/null
    settings_status=$(curl -sS -o /dev/null -w '%{http_code}' \
      -X PUT "$es_url/_all/_settings?expand_wildcards=all&ignore_unavailable=true" \
      -H 'Content-Type: application/json' \
      -d '{"index":{"number_of_replicas":0}}')
    [[ "$settings_status" == 200 || "$settings_status" == 404 ]] || {
      echo "failed to set Elasticsearch replicas: HTTP $settings_status" >&2
      exit 6
    }
    echo "Started Elasticsearch :$INFRA_ES_PORT and Milvus :$INFRA_MILVUS_LOW_PORT/:$INFRA_MILVUS_HIGH_PORT."
    echo "Wait until './mem2-lme infra status' shows all containers running, then run setup/doctor."
    ;;
  down)
    docker compose -f "$compose" down
    echo "Stopped containers; named data volumes were preserved."
    ;;
  status)
    docker compose -f "$compose" ps
    ;;
  *)
    echo "usage: ./mem2-lme infra up|down|status" >&2
    exit 2
    ;;
esac
