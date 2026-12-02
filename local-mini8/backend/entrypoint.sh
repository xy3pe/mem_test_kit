#!/usr/bin/env bash
set -eu
milvus_preload=${LD_PRELOAD:-}
unset LD_PRELOAD
redis=/opt/bench-redis
ld_musl=$(ls "$redis"/lib/ld-musl-*.so.1 2>/dev/null | head -n 1)
if [[ -z "$ld_musl" ]]; then
  echo "Missing musl dynamic loader under $redis/lib" >&2
  exit 1
fi
musl=("$ld_musl" --library-path "$redis/lib:$redis/usr-lib")

if [[ ${1:-start} == health ]]; then
  [[ "$("${musl[@]}" "$redis/bin/redis-cli" ping)" == PONG ]]
  curl -fsS --max-time 3 'http://127.0.0.1:9200/_cluster/health?wait_for_status=yellow&timeout=2s' >/dev/null
  curl -fsS --max-time 3 http://127.0.0.1:9091/healthz >/dev/null
  exit 0
fi

if [[ ${1:-start} == flush ]]; then
  "${musl[@]}" "$redis/bin/redis-cli" SAVE >/dev/null
  curl -fsS --max-time 30 -X POST 'http://127.0.0.1:9200/_flush' >/dev/null
  exit 0
fi

# All three state directories land on the same explicit host bind mount.
mountpoint -q /bench-data || { echo 'Missing /bench-data bind mount' >&2; exit 1; }
mkdir -p /bench-data/{redis,elasticsearch,milvus} /tmp/bench-es-logs
chown 1000:0 /bench-data/elasticsearch /tmp/bench-es-logs

# ES reads its own bundled JDK; its native library search path must stay independent of Milvus.
pids=()
shutdown() {
  trap - TERM INT EXIT
  if (( ${#pids[@]} )); then
    kill -TERM "${pids[@]}" 2>/dev/null || true
    wait || true
  fi
}
trap shutdown EXIT
trap 'exit 0' INT TERM

es_java_opts="${ES_JAVA_OPTS:--Xms1g -Xmx1g -XX:ActiveProcessorCount=4}"
es_max_shards="${ES_MAX_SHARDS_PER_NODE:-2000}"

"${musl[@]}" "$redis/bin/redis-server" --bind 0.0.0.0 --protected-mode no --dir /bench-data/redis --appendonly yes &
pids+=("$!")
env -u LD_LIBRARY_PATH ES_JAVA_OPTS="$es_java_opts" \
  setpriv --reuid=1000 --regid=0 --clear-groups /opt/bench-es/bin/elasticsearch \
  -Ediscovery.type=single-node -Expack.security.enabled=false -Expack.ml.enabled=false \
  -Enode.store.allow_mmap=false -Ehttp.host=0.0.0.0 -Etransport.host=127.0.0.1 \
  -Ecluster.max_shards_per_node="$es_max_shards" \
  -Epath.data=/bench-data/elasticsearch -Epath.logs=/tmp/bench-es-logs &
pids+=("$!")
env LD_PRELOAD="$milvus_preload" /milvus/bin/milvus run standalone &
pids+=("$!")
wait -n || true
echo 'A backend process exited; stopping bundled services.' >&2
exit 1
