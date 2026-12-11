"""Minimal per-run ephemeral 3-in-1 (Redis + Elasticsearch + Milvus) Docker backend."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.errors import MemEvalError

DEFAULT_BACKEND_IMAGE = "mem-eval-backends:latest"
DEFAULT_MILVUS_TIMETICK_MS = 50
EPHEMERAL_ROLE_LABEL = "mem_eval.role=ephemeral-backend"
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_STRICT_UINT_RE = re.compile(r"^[0-9]+$")


class BackendContainerError(MemEvalError, RuntimeError):
    """Raised when starting or inspecting a per-run backend container fails."""


EphemeralBackendError = BackendContainerError


@dataclass(frozen=True)
class EphemeralBackend:
    """Connection endpoints and backing storage metadata for a running ephemeral backend."""

    container_name: str
    redis_port: int
    es_port: int
    milvus_port: int
    host: str = "127.0.0.1"
    data_dir: Path | None = None
    volume_name: str | None = None

    def env_overrides(self) -> dict[str, str]:
        """Return environment variable overrides routing SUT storage to this container."""
        return {
            "REDIS_HOST": self.host,
            "REDIS_PORT": str(self.redis_port),
            "ES_URL": f"http://{self.host}:{self.es_port}",
            "ES_HOSTS": f"http://{self.host}:{self.es_port}",
            "MILVUS_LOW": f"http://{self.host}:{self.milvus_port}",
            "MILVUS_HIGH": f"http://{self.host}:{self.milvus_port}",
            "MINI8_BACKEND_MODE": "external",
            "MINI8_EPHEMERAL_BACKEND": "1",
        }


EphemeralBackendEndpoints = EphemeralBackend


@dataclass(frozen=True)
class EphemeralBackendOptions:
    """Runtime and resource options for ``ephemeral_backend``."""

    target_id: str
    image: str | None = None
    keep_data: bool = False
    seed_data_dir: Path | None = None
    data_dir_override: Path | None = None
    direct_ip: str | None = None
    cpus: str | None = None
    memory: str | None = None
    es_java_opts: str | None = None
    milvus_timetick_ms: int | str | None = None
    startup_timeout: float = 120.0
    poll_interval: float = 2.0
    docker_bin: str = "docker"


def _resolve_milvus_timetick_ms(raw: int | str | None) -> int | None:
    if raw is None:
        text = os.getenv(
            "MINI8_BACKEND_MILVUS_TIMETICK_MS", str(DEFAULT_MILVUS_TIMETICK_MS)
        ).strip()
    elif isinstance(raw, bool):
        raise ValueError(f"Invalid milvus_timetick_ms: {raw!r}")
    else:
        text = str(raw).strip()
    if not text or text.lower() == "default" or text == "0":
        return None
    if not _STRICT_UINT_RE.fullmatch(text):
        raise ValueError(
            "MINI8_BACKEND_MILVUS_TIMETICK_MS must be an integer in [10, 5000] "
            f"or 'default', got {raw!r}"
        )
    value = int(text)
    if value < 10 or value > 5000:
        raise ValueError(f"MINI8_BACKEND_MILVUS_TIMETICK_MS must be in [10, 5000], got {value}")
    return value


def _direct_ip_mode(raw: str | None = None) -> str:
    text = (
        (raw if raw is not None else os.getenv("MINI8_BACKEND_DIRECT_IP", "auto")).strip().lower()
    )
    if text in {"", "auto"}:
        return "auto"
    if text in {"1", "true", "yes", "on"}:
        return "on"
    if text in {"0", "false", "no", "off"}:
        return "off"
    raise ValueError(f"Invalid MINI8_BACKEND_DIRECT_IP={raw!r}; expected auto, 1, or 0")


def _should_use_direct_ip(mode: str) -> bool:
    if mode == "off":
        return False
    if mode == "on":
        return sys.platform == "linux"
    return sys.platform == "linux" and Path("/sys/class/net/docker0").is_dir()


def _parse_container_ip(raw_output: str) -> str:
    for token in raw_output.replace(",", " ").split():
        cand = token.strip()
        if cand and re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", cand):
            return cand
    return ""


def _tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _run_docker(
    docker_bin: str,
    args: Sequence[str],
    *,
    check: bool = True,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [docker_bin, *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    raw = ""
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            raw = proc_cmdline.read_bytes().replace(b"\x00", b" ").decode("utf-8", "ignore")
        except OSError:
            return True
    elif sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                check=False,
                timeout=2.0,
            )
            raw = (proc.stdout or "") if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return True
    cmd = raw.strip().lower()
    return not (cmd and "python" not in cmd and "daily_runner" not in cmd)


def _configure_es_disk_watermarks(host: str, es_port: int, *, timeout: float = 5.0) -> bool:
    """Switch ephemeral ES disk watermarks from percentages to absolute free byte thresholds."""
    low = os.getenv("MINI8_BACKEND_ES_DISK_LOW", "4gb").strip() or "4gb"
    high = os.getenv("MINI8_BACKEND_ES_DISK_HIGH", "2gb").strip() or "2gb"
    flood = os.getenv("MINI8_BACKEND_ES_DISK_FLOOD", "1gb").strip() or "1gb"
    payload = json.dumps(
        {
            "transient": {
                "cluster.routing.allocation.disk.threshold_enabled": True,
                "cluster.routing.allocation.disk.watermark.low": low,
                "cluster.routing.allocation.disk.watermark.high": high,
                "cluster.routing.allocation.disk.watermark.flood_stage": flood,
            }
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"http://{host}:{es_port}/_cluster/settings",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except (OSError, urllib.error.URLError, ValueError):
        return False


def _parse_docker_port(raw_output: str, container_port: str) -> int:
    for line in raw_output.splitlines():
        text = line.strip()
        if not text:
            continue
        host_port = text.rsplit(":", 1)[-1]
        if host_port.isdigit():
            return int(host_port)
    raise BackendContainerError(f"Failed to parse host port for {container_port}: {raw_output!r}")


def cleanup_orphaned_containers(*, docker_bin: str = "docker") -> list[str]:
    """Remove any leftover ephemeral backend containers whose owner PID has exited."""
    removed: list[str] = []
    res = _run_docker(
        docker_bin,
        ["ps", "-aq", "--filter", f"label={EPHEMERAL_ROLE_LABEL}"],
        check=False,
    )
    if res.returncode != 0:
        return removed
    cids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    fmt = (
        '{{index .Config.Labels "mem_eval.owner_pid"}}|'
        '{{index .Config.Labels "mem_eval.data_dir"}}|'
        '{{index .Config.Labels "mem_eval.keep_data"}}|'
        '{{index .Config.Labels "mem_eval.volume_name"}}'
    )
    for cid in cids:
        insp = _run_docker(docker_bin, ["inspect", "-f", fmt, cid], check=False)
        if insp.returncode != 0:
            continue
        parts = (insp.stdout.strip().split("|") + ["", "", "", ""])[:4]
        owner_raw, data_raw, keep_raw, vol_raw = parts
        try:
            owner_pid = int(owner_raw)
        except ValueError:
            owner_pid = -1
        if owner_pid > 0 and _pid_alive(owner_pid):
            continue
        _run_docker(docker_bin, ["rm", "-fv", cid], check=False)
        removed.append(cid)
        if vol_raw and keep_raw.lower() != "true":
            _run_docker(docker_bin, ["volume", "rm", "-f", vol_raw], check=False)
        if data_raw and keep_raw.lower() != "true":
            data_path = Path(data_raw)
            if data_path.name == ".backend-tmp" and data_path.is_dir():
                shutil.rmtree(data_path, ignore_errors=True)
    return removed


cleanup_orphan_containers = cleanup_orphaned_containers


def check_ephemeral_docker_ready(
    *,
    image: str | None = None,
    docker_bin: str = "docker",
) -> tuple[bool, str]:
    """Verify Docker daemon reachability and presence of the ephemeral backend image."""
    resolved_image = (image or os.getenv("MINI8_BACKEND_IMAGE") or DEFAULT_BACKEND_IMAGE).strip()
    info = _run_docker(docker_bin, ["info"], check=False, timeout=15.0)
    if info.returncode != 0:
        return False, f"docker daemon unreachable: {(info.stderr or info.stdout).strip()}"
    img = _run_docker(docker_bin, ["image", "inspect", resolved_image], check=False, timeout=15.0)
    if img.returncode != 0:
        return (
            False,
            f"backend image {resolved_image!r} not found "
            f"(build with: docker build -t {resolved_image} deploy/backend)",
        )
    return True, f"docker ready, image={resolved_image}"


def _prepare_bind_mount_dir(data_dir: Path) -> None:
    """Create /bench-data subdirectories and keep the mount root traversable by uid 1000."""
    for sub in ("redis", "elasticsearch", "milvus"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, 0o755)


def _prepare_mount(
    run_root: Path,
    slug: str,
    suffix: str,
    opts: EphemeralBackendOptions,
) -> tuple[Path | None, str | None, str]:
    bind_dir: Path | None = None
    if opts.seed_data_dir is not None:
        bind_dir = Path(opts.seed_data_dir).resolve()
    elif opts.data_dir_override is not None:
        bind_dir = Path(opts.data_dir_override).resolve()
    elif opts.keep_data:
        bind_dir = run_root / "backend-data"

    if bind_dir is not None:
        _prepare_bind_mount_dir(bind_dir)
        return bind_dir, None, f"type=bind,source={bind_dir},target=/bench-data"
    volume_name = f"mem-eval-vol-{slug}-{suffix}"
    return None, volume_name, f"type=volume,source={volume_name},target=/bench-data"


def _build_docker_run_args(
    name: str,
    run_root: Path,
    mount_info: tuple[Path | None, str | None, str],
    opts: EphemeralBackendOptions,
    *,
    publish_ports: bool,
) -> list[str]:
    data_dir, volume_name, mount_spec = mount_info
    resolved_image = (
        opts.image or os.getenv("MINI8_BACKEND_IMAGE") or DEFAULT_BACKEND_IMAGE
    ).strip()
    resolved_cpus = (opts.cpus or os.getenv("MINI8_BACKEND_CPUS") or "4").strip()
    resolved_mem = (opts.memory or os.getenv("MINI8_BACKEND_MEMORY") or "6g").strip()
    resolved_es_opts = (
        opts.es_java_opts
        or os.getenv("MINI8_BACKEND_ES_JAVA_OPTS")
        or "-Xms1g -Xmx1g -XX:ActiveProcessorCount=4"
    ).strip()
    labels = (
        EPHEMERAL_ROLE_LABEL,
        f"mem_eval.owner_pid={os.getpid()}",
        f"mem_eval.run_dir={run_root}",
        f"mem_eval.data_dir={data_dir or ''}",
        f"mem_eval.volume_name={volume_name or ''}",
        f"mem_eval.keep_data={'true' if opts.keep_data else 'false'}",
    )
    base_flags = [
        ("name", name),
        ("stop-timeout", "60"),
        ("shm-size", "512m"),
        ("ulimit", "nofile=65536:65536"),
        ("cpus", resolved_cpus),
        ("memory", resolved_mem),
        ("log-opt", "max-size=50m"),
        ("log-opt", "max-file=2"),
    ]
    args = ["run", "-d"]
    for flag, val in base_flags:
        args.extend([f"--{flag}", val])
    for label in labels:
        args.extend(["--label", label])
    args.extend(["-e", f"ES_JAVA_OPTS={resolved_es_opts}"])
    redis_aof = (
        os.getenv("MINI8_BACKEND_REDIS_APPENDONLY") or os.getenv("REDIS_APPENDONLY") or ""
    ).strip()
    if redis_aof:
        args.extend(["-e", f"REDIS_APPENDONLY={redis_aof}"])
    es_mmap = (os.getenv("MINI8_BACKEND_ES_ALLOW_MMAP") or os.getenv("ES_ALLOW_MMAP") or "").strip()
    if es_mmap:
        args.extend(["-e", f"ES_ALLOW_MMAP={es_mmap}"])
    timetick_ms = _resolve_milvus_timetick_ms(opts.milvus_timetick_ms)
    if timetick_ms is not None:
        args.extend(["-e", f"PROXY_TIMETICKINTERVAL={timetick_ms}"])
    args.extend(["--mount", mount_spec])
    if publish_ports:
        args.extend(["-p", "127.0.0.1:0:6379", "-p", "127.0.0.1:0:9200", "-p", "127.0.0.1:0:19530"])
    args.append(resolved_image)
    return args


def _start_and_wait_healthy(
    docker_bin: str,
    name: str,
    docker_args: list[str],
    *,
    startup_timeout: float,
    poll_interval: float,
) -> None:
    res = _run_docker(docker_bin, docker_args, check=False, timeout=60.0)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise BackendContainerError(f"Failed to start ephemeral backend container {name}: {detail}")
    deadline = time.monotonic() + max(5.0, float(startup_timeout))
    health_fmt = "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}"
    while True:
        insp = _run_docker(
            docker_bin, ["inspect", "-f", health_fmt, name], check=False, timeout=15.0
        )
        last_state = insp.stdout.strip() if insp.returncode == 0 else "inspect_error"
        if last_state == "running healthy":
            return
        failed_state = any(bad in last_state for bad in ("exited", "dead", "running unhealthy"))
        if failed_state or time.monotonic() >= deadline:
            logs = _run_docker(docker_bin, ["logs", "--tail", "40", name], check=False)
            detail = (logs.stdout + "\n" + logs.stderr).strip()
            raise BackendContainerError(
                f"Ephemeral backend {name} failed to become healthy (state={last_state!r}):\n"
                f"{detail}"
            )
        time.sleep(max(0.1, poll_interval))


def _teardown_container(
    docker_bin: str,
    container_name: str,
    *,
    started: bool,
    keep_data: bool,
    mount_info: tuple[Path | None, str | None, str],
) -> None:
    data_dir, volume_name, _ = mount_info
    if started:
        if keep_data:
            _run_docker(
                docker_bin,
                ["exec", container_name, "/usr/local/bin/bench-services", "flush"],
                check=False,
                timeout=45.0,
            )
            _run_docker(docker_bin, ["stop", "-t", "60", container_name], check=False, timeout=75.0)
            _run_docker(docker_bin, ["rm", "-f", container_name], check=False, timeout=30.0)
        else:
            _run_docker(docker_bin, ["rm", "-fv", container_name], check=False, timeout=45.0)
    if not keep_data and volume_name:
        _run_docker(docker_bin, ["volume", "rm", "-f", volume_name], check=False, timeout=30.0)
    if not keep_data and data_dir is not None and data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)


def _resolve_published_ports(docker_bin: str, container_name: str) -> tuple[int, int, int]:
    ports = []
    for port_spec in ("6379/tcp", "9200/tcp", "19530/tcp"):
        raw = _run_docker(docker_bin, ["port", container_name, port_spec]).stdout
        ports.append(_parse_docker_port(raw, port_spec))
    return ports[0], ports[1], ports[2]


@contextmanager
def ephemeral_backend(
    run_dir: Path,
    *,
    target_id: str = "",
    options: EphemeralBackendOptions | None = None,
    **kwargs: Any,
) -> Iterator[EphemeralBackend]:
    """Start an isolated per-run 3-in-1 container and guarantee cleanup on exit."""
    opts = (
        options if options is not None else EphemeralBackendOptions(target_id=target_id, **kwargs)
    )
    use_direct_ip = _should_use_direct_ip(_direct_ip_mode(opts.direct_ip))
    cleanup_orphaned_containers(docker_bin=opts.docker_bin)

    run_root = Path(run_dir).resolve()
    slug = _SAFE_SLUG_RE.sub("-", opts.target_id).strip("-")[:32] or "run"
    suffix = uuid.uuid4().hex[:8]
    container_name = f"mem-eval-run-{slug}-{suffix}"
    mount_info = _prepare_mount(run_root, slug, suffix, opts)
    data_dir, volume_name, _ = mount_info

    started = False
    try:
        host = "127.0.0.1"
        if use_direct_ip:
            args = _build_docker_run_args(
                container_name, run_root, mount_info, opts, publish_ports=False
            )
            _start_and_wait_healthy(
                opts.docker_bin,
                container_name,
                args,
                startup_timeout=opts.startup_timeout,
                poll_interval=opts.poll_interval,
            )
            started = True
            ip_fmt = "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}"
            ip_insp = _run_docker(
                opts.docker_bin,
                ["inspect", "-f", ip_fmt, container_name],
                check=False,
                timeout=15.0,
            )
            bridge_ip = _parse_container_ip(ip_insp.stdout if ip_insp.returncode == 0 else "")
            if bridge_ip and _tcp_reachable(bridge_ip, 6379, timeout=2.0):
                host = bridge_ip
                redis_port, es_port, milvus_port = 6379, 9200, 19530
            else:
                _run_docker(
                    opts.docker_bin, ["rm", "-fv", container_name], check=False, timeout=45.0
                )
                started = False
                use_direct_ip = False
        if not use_direct_ip:
            args = _build_docker_run_args(
                container_name, run_root, mount_info, opts, publish_ports=True
            )
            _start_and_wait_healthy(
                opts.docker_bin,
                container_name,
                args,
                startup_timeout=opts.startup_timeout,
                poll_interval=opts.poll_interval,
            )
            started = True
            redis_port, es_port, milvus_port = _resolve_published_ports(
                opts.docker_bin, container_name
            )
        _configure_es_disk_watermarks(host, es_port)
        yield EphemeralBackend(
            container_name=container_name,
            redis_port=redis_port,
            es_port=es_port,
            milvus_port=milvus_port,
            host=host,
            data_dir=data_dir,
            volume_name=volume_name,
        )
    finally:
        _teardown_container(
            opts.docker_bin,
            container_name,
            started=started,
            keep_data=opts.keep_data,
            mount_info=mount_info,
        )


__all__ = [
    "DEFAULT_BACKEND_IMAGE",
    "DEFAULT_MILVUS_TIMETICK_MS",
    "EPHEMERAL_ROLE_LABEL",
    "BackendContainerError",
    "EphemeralBackend",
    "EphemeralBackendEndpoints",
    "EphemeralBackendError",
    "EphemeralBackendOptions",
    "check_ephemeral_docker_ready",
    "cleanup_orphan_containers",
    "cleanup_orphaned_containers",
    "ephemeral_backend",
]
