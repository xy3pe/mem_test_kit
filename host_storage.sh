#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
CONFIG=${MEM2_LME_CONFIG:-"$ROOT/config.env"}
if [[ -f "$CONFIG" ]]; then
  # shellcheck disable=SC1090
  source "$CONFIG"
fi

HOST_CACHE_ROOT=${HOST_CACHE_ROOT:-/home/agent-memory/cache}
DOCKER_DATA_ROOT=${DOCKER_DATA_ROOT:-/home/agent-memory/storage/docker}
CONTAINERD_DATA_ROOT=${CONTAINERD_DATA_ROOT:-/home/agent-memory/storage/containerd}

usage() {
  echo "usage: ./mem2-lme storage status|migrate" >&2
}

containerd_root() {
  containerd config dump 2>/dev/null | awk -F"'" '/^root = / {print $2; exit}'
}

status() {
  local docker_root="unavailable" ctr_root="unavailable"
  command -v docker >/dev/null 2>&1 && docker_root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || printf unavailable)
  command -v containerd >/dev/null 2>&1 && ctr_root=$(containerd_root || printf unavailable)
  printf 'docker_data_root=%s\n' "$docker_root"
  printf 'containerd_data_root=%s\n' "$ctr_root"
  printf 'configured_docker_data_root=%s\n' "$DOCKER_DATA_ROOT"
  printf 'configured_containerd_data_root=%s\n' "$CONTAINERD_DATA_ROOT"
  printf 'host_cache_root=%s\n' "$HOST_CACHE_ROOT"
  df -h / /home
  for path in "$docker_root" "$ctr_root" "$HOST_CACHE_ROOT"; do
    [[ "$path" == /* && -e "$path" ]] && du -sh "$path" 2>/dev/null || true
  done
}

write_docker_config() {
  python3 - "$DOCKER_DATA_ROOT" <<'PY'
import json
import os
import sys
from pathlib import Path

path = Path("/etc/docker/daemon.json")
data = json.loads(path.read_text()) if path.exists() else {}
data["data-root"] = sys.argv[1]
tmp = path.with_suffix(".json.tmp")
tmp.parent.mkdir(parents=True, exist_ok=True)
tmp.write_text(json.dumps(data, indent=2) + "\n")
os.replace(tmp, path)
PY
}

write_containerd_config() {
  python3 - "$CONTAINERD_DATA_ROOT" <<'PY'
import re
import sys
from pathlib import Path

path = Path("/etc/containerd/config.toml")
lines = path.read_text().splitlines() if path.exists() else ["version = 3", "state = '/run/containerd'"]
replacement = f"root = '{sys.argv[1]}'"
found = False
for index, line in enumerate(lines):
    if line.startswith("["):
        break
    if re.match(r"^\s*root\s*=", line):
        lines[index] = replacement
        found = True
        break
if not found:
    index = next((i + 1 for i, line in enumerate(lines) if re.match(r"^\s*version\s*=", line)), 0)
    lines.insert(index, replacement)
path.parent.mkdir(parents=True, exist_ok=True)
tmp = path.with_suffix(".toml.tmp")
tmp.write_text("\n".join(lines) + "\n")
tmp.replace(path)
PY
}

migrate_cache() {
  local root_cache="$HOST_CACHE_ROOT/root" old_cache="/root/.cache"
  mkdir -p "$root_cache" "$HOST_CACHE_ROOT/apt/archives/partial"
  if [[ ! -L "$old_cache" ]]; then
    mkdir -p "$old_cache"
    rsync -aHAXx --numeric-ids "$old_cache/" "$root_cache/"
    rm -rf "$old_cache"
    ln -s "$root_cache" "$old_cache"
  fi
  cat >/etc/apt/apt.conf.d/99-agent-memory-home-cache <<EOF
Dir::Cache "$HOST_CACHE_ROOT/apt";
Dir::Cache::archives "archives";
EOF
}

migrate() {
  [[ ${EUID:-$(id -u)} -eq 0 ]] || { echo "storage migration must run as root" >&2; exit 2; }
  for cmd in docker containerd rsync systemctl python3; do
    command -v "$cmd" >/dev/null 2>&1 || { echo "missing command: $cmd" >&2; exit 2; }
  done

  local old_docker old_containerd stamp backup before_names missing
  old_docker=$(docker info --format '{{.DockerRootDir}}')
  old_containerd=$(containerd_root)
  stamp=$(date +%Y%m%d-%H%M%S)
  backup="/home/agent-memory/storage-migration-$stamp"
  before_names="$backup/running-containers.before"
  mkdir -p "$backup" "$DOCKER_DATA_ROOT" "$CONTAINERD_DATA_ROOT"
  docker ps --format '{{.Names}}' | sort >"$before_names"
  [[ -f /etc/docker/daemon.json ]] && cp -a /etc/docker/daemon.json "$backup/daemon.json.before"
  [[ -f /etc/containerd/config.toml ]] && cp -a /etc/containerd/config.toml "$backup/containerd-config.toml.before"

  if [[ "$old_docker" != "$DOCKER_DATA_ROOT" || "$old_containerd" != "$CONTAINERD_DATA_ROOT" ]]; then
    systemctl stop docker.service docker.socket containerd.service
    [[ "$old_docker" == "$DOCKER_DATA_ROOT" ]] || rsync -aHAXx --numeric-ids --delete "$old_docker/" "$DOCKER_DATA_ROOT/"
    [[ "$old_containerd" == "$CONTAINERD_DATA_ROOT" ]] || rsync -aHAXx --numeric-ids --delete "$old_containerd/" "$CONTAINERD_DATA_ROOT/"
    write_docker_config
    write_containerd_config
    systemctl start containerd.service docker.service

    for _ in $(seq 1 60); do
      missing=$(comm -23 "$before_names" <(docker ps --format '{{.Names}}' 2>/dev/null | sort) || true)
      [[ -z "$missing" ]] && break
      sleep 2
    done
    [[ "$(docker info --format '{{.DockerRootDir}}')" == "$DOCKER_DATA_ROOT" ]] || { echo "Docker did not switch data-root" >&2; exit 4; }
    [[ "$(containerd_root)" == "$CONTAINERD_DATA_ROOT" ]] || { echo "containerd did not switch root" >&2; exit 4; }
    [[ -z "$missing" ]] || { printf 'containers not restored:\n%s\n' "$missing" >&2; exit 5; }

    [[ "$old_docker" == "$DOCKER_DATA_ROOT" ]] || rm -rf --one-file-system "$old_docker"
    [[ "$old_containerd" == "$CONTAINERD_DATA_ROOT" ]] || rm -rf --one-file-system "$old_containerd"
  fi

  migrate_cache
  echo "Storage migration complete. Configuration backup: $backup"
  status
}

case ${1:-status} in
  status) status ;;
  migrate) migrate ;;
  *) usage; exit 2 ;;
esac
