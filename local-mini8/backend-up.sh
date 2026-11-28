#!/usr/bin/env bash
set -euo pipefail
root="${DAILY_BENCH_ROOT:-/Volumes/data1/agent-memory-daily-bench}"
mount="$root/data"
image=agent-memory-daily-backends:2.4.13-1
name=agent-memory-daily-backends
docker_cmd=(docker --context colima-daily-bench)
if ! "${docker_cmd[@]}" info >/dev/null 2>&1; then
  colima start daily-bench --activate=false --runtime docker --vm-type vz --cpu 4 --memory 6 --disk 36 --mount "$mount:w"
fi
# A missing guest mount must not silently create a directory in the VM.
colima ssh --profile daily-bench -- findmnt -n -M "$mount" -t virtiofs >/dev/null
if ! "${docker_cmd[@]}" image inspect "$image" >/dev/null 2>&1; then
  "${docker_cmd[@]}" image load -i "$root/image/backends-linux-arm64.tar"
fi
if "${docker_cmd[@]}" container inspect "$name" >/dev/null 2>&1; then
  actual=$("${docker_cmd[@]}" inspect -f '{{range .Mounts}}{{if eq .Destination "/bench-data"}}{{.Type}} {{.Source}}{{end}}{{end}}' "$name")
  [[ "$actual" == "bind $mount" ]] || { echo "Unexpected data mount: $actual" >&2; exit 1; }
  expected=$("${docker_cmd[@]}" image inspect -f '{{.Id}}' "$image")
  [[ "$("${docker_cmd[@]}" container inspect -f '{{.Image}}' "$name")" == "$expected" ]] || { echo 'Existing container uses a different image.' >&2; exit 1; }
  if [[ "$("${docker_cmd[@]}" inspect -f '{{.State.Running}}' "$name")" != true ]]; then
    "${docker_cmd[@]}" start "$name" >/dev/null
  fi
else
  "${docker_cmd[@]}" run -d --name "$name" --stop-timeout 75 --shm-size 512m \
    --ulimit nofile=65536:65536 --cpus 4 --memory 5g \
    --log-opt max-size=50m --log-opt max-file=3 \
    --mount "type=bind,source=$mount,target=/bench-data" \
    -p 127.0.0.1:16483:6379 -p 127.0.0.1:19200:9200 -p 127.0.0.1:19539:19530 "$image" >/dev/null
fi
for ((i=0;i<90;i++)); do
  state=$("${docker_cmd[@]}" inspect -f '{{.State.Status}} {{.State.Health.Status}}' "$name")
  case "$state" in
    "running healthy") echo "Redis, Elasticsearch and Milvus are healthy"; exit 0 ;;
    exited*|dead*|"running unhealthy") break ;;
  esac
  sleep 2
done
echo "Backend startup failed: $state" >&2
"${docker_cmd[@]}" logs --tail 35 "$name" >&2
exit 1
