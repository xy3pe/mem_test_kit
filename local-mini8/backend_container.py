"""Minimal per-run ephemeral 3-in-1 (Redis + Elasticsearch + Milvus) Docker backend."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

DEFAULT_BACKEND_IMAGE = "agent-memory-daily-backends:v2"
DEFAULT_MILVUS_TIMETICK_MS = 50
EPHEMERAL_ROLE_LABEL = "mem2.role=ephemeral-backend"
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_STRICT_UINT_RE = re.compile(r"^[0-9]+$")


def _resolve_milvus_timetick_ms(raw: int | str | None) -> int | None:
    """Validate optional Milvus proxy.timeTickInterval override (ms).

    Returns ``None`` when explicitly disabled (``""``, ``"0"``, ``"default"``) so
    Milvus falls back to its built-in 200ms default.
    """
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
            f"MINI8_BACKEND_MILVUS_TIMETICK_MS must be an integer in [10, 5000] or 'default', got {raw!r}"
        )
    value = int(text)
    if value < 10 or value > 5000:
        raise ValueError(
            f"MINI8_BACKEND_MILVUS_TIMETICK_MS must be in [10, 5000], got {value}"
        )
    return value


class EphemeralBackendError(RuntimeError):
    """Raised when starting or inspecting a per-run backend container fails."""


@dataclass(frozen=True)
class EphemeralBackendEndpoints:
    container_name: str
    redis_port: int
    es_port: int
    milvus_port: int
    data_dir: Path | None = None
    volume_name: str | None = None

    def env_overrides(self) -> dict[str, str]:
        return {
            "REDIS_PORT": str(self.redis_port),
            "ES_URL": f"http://127.0.0.1:{self.es_port}",
            "ES_HOSTS": f"http://127.0.0.1:{self.es_port}",
            "MILVUS_LOW": f"http://127.0.0.1:{self.milvus_port}",
            "MILVUS_HIGH": f"http://127.0.0.1:{self.milvus_port}",
            "MINI8_BACKEND_MODE": "external",
            "MINI8_EPHEMERAL_BACKEND": "1",
        }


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
    # Guard against PID reuse by checking that the live process still looks like Python/daily_runner.
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            raw = proc_cmdline.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
            if raw.strip() and "python" not in raw and "daily_runner" not in raw:
                return False
        except OSError:
            pass
    elif sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                check=False,
                timeout=2.0,
            )
            raw = (proc.stdout or "").strip().lower()
            if proc.returncode == 0 and raw and "python" not in raw and "daily_runner" not in raw:
                return False
        except (OSError, subprocess.SubprocessError):
            pass
    return True


def _parse_docker_port(raw_output: str, container_port: str) -> int:
    for line in raw_output.splitlines():
        text = line.strip()
        if not text:
            continue
        # Typical docker port output: "127.0.0.1:49153" or "0.0.0.0:49153"
        host_port = text.rsplit(":", 1)[-1]
        if host_port.isdigit():
            return int(host_port)
    raise EphemeralBackendError(
        f"Failed to parse host port for {container_port}: {raw_output!r}"
    )


def cleanup_orphan_containers(*, docker_bin: str = "docker") -> list[str]:
    """Remove any leftover ephemeral backend containers whose owner PID has exited."""
    removed: list[str] = []
    res = _run_docker(
        docker_bin,
        [
            "ps",
            "-aq",
            "--filter",
            f"label={EPHEMERAL_ROLE_LABEL}",
        ],
        check=False,
    )
    if res.returncode != 0:
        return removed
    cids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    for cid in cids:
        insp = _run_docker(
            docker_bin,
            [
                "inspect",
                "-f",
                "{{index .Config.Labels \"mem2.owner_pid\"}}|{{index .Config.Labels \"mem2.data_dir\"}}|{{index .Config.Labels \"mem2.keep_data\"}}|{{index .Config.Labels \"mem2.volume_name\"}}",
                cid,
            ],
            check=False,
        )
        if insp.returncode != 0:
            continue
        parts = insp.stdout.strip().split("|")
        owner_raw = parts[0] if len(parts) > 0 else ""
        data_raw = parts[1] if len(parts) > 1 else ""
        keep_raw = parts[2] if len(parts) > 2 else ""
        vol_raw = parts[3] if len(parts) > 3 else ""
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


def check_ephemeral_docker_ready(
    *,
    image: str | None = None,
    docker_bin: str = "docker",
) -> tuple[bool, str]:
    resolved_image = (
        image or os.getenv("MINI8_BACKEND_IMAGE") or DEFAULT_BACKEND_IMAGE
    ).strip()
    info = _run_docker(docker_bin, ["info"], check=False, timeout=15.0)
    if info.returncode != 0:
        return False, f"docker daemon unreachable: {(info.stderr or info.stdout).strip()}"
    img = _run_docker(
        docker_bin, ["image", "inspect", resolved_image], check=False, timeout=15.0
    )
    if img.returncode != 0:
        return (
            False,
            f"backend image {resolved_image!r} not found (build with: docker build -t {resolved_image} local-mini8/backend)",
        )
    return True, f"docker ready, image={resolved_image}"


@contextmanager
def ephemeral_backend(
    run_dir: Path,
    *,
    target_id: str,
    image: str | None = None,
    keep_data: bool = False,
    cpus: str | None = None,
    memory: str | None = None,
    es_java_opts: str | None = None,
    milvus_timetick_ms: int | str | None = None,
    startup_timeout: float = 120.0,
    poll_interval: float = 2.0,
    docker_bin: str = "docker",
) -> Iterator[EphemeralBackendEndpoints]:
    """Start an isolated per-run 3-in-1 container and guarantee cleanup on exit."""
    resolved_image = (
        image or os.getenv("MINI8_BACKEND_IMAGE") or DEFAULT_BACKEND_IMAGE
    ).strip()
    resolved_cpus = (cpus or os.getenv("MINI8_BACKEND_CPUS") or "4").strip()
    resolved_mem = (memory or os.getenv("MINI8_BACKEND_MEMORY") or "6g").strip()
    resolved_es_opts = (
        es_java_opts
        or os.getenv("MINI8_BACKEND_ES_JAVA_OPTS")
        or "-Xms1g -Xmx1g -XX:ActiveProcessorCount=4"
    ).strip()

    cleanup_orphan_containers(docker_bin=docker_bin)

    run_root = Path(run_dir).resolve()
    slug = _SAFE_SLUG_RE.sub("-", target_id).strip("-")[:32] or "run"
    suffix = uuid.uuid4().hex[:8]
    container_name = f"mem2-run-{slug}-{suffix}"
    data_dir: Path | None = None
    volume_name: str | None = None
    if keep_data:
        data_dir = run_root / "backend-data"
        for sub in ("redis", "elasticsearch", "milvus"):
            (data_dir / sub).mkdir(parents=True, exist_ok=True)
        mount_spec = f"type=bind,source={data_dir},target=/bench-data"
    else:
        volume_name = f"mem2-vol-{slug}-{suffix}"
        mount_spec = f"type=volume,source={volume_name},target=/bench-data"

    docker_args = [
        "run",
        "-d",
        "--name",
        container_name,
        "--stop-timeout",
        "60",
        "--shm-size",
        "512m",
        "--ulimit",
        "nofile=65536:65536",
        "--cpus",
        resolved_cpus,
        "--memory",
        resolved_mem,
        "--log-opt",
        "max-size=50m",
        "--log-opt",
        "max-file=2",
        "--label",
        EPHEMERAL_ROLE_LABEL,
        "--label",
        f"mem2.owner_pid={os.getpid()}",
        "--label",
        f"mem2.run_dir={run_root}",
        "--label",
        f"mem2.data_dir={data_dir or ''}",
        "--label",
        f"mem2.volume_name={volume_name or ''}",
        "--label",
        f"mem2.keep_data={'true' if keep_data else 'false'}",
        "-e",
        f"ES_JAVA_OPTS={resolved_es_opts}",
    ]
    resolved_redis_appendonly = (
        os.getenv("MINI8_BACKEND_REDIS_APPENDONLY")
        or os.getenv("REDIS_APPENDONLY")
        or ""
    ).strip()
    if resolved_redis_appendonly:
        docker_args.extend(["-e", f"REDIS_APPENDONLY={resolved_redis_appendonly}"])
    resolved_es_allow_mmap = (
        os.getenv("MINI8_BACKEND_ES_ALLOW_MMAP")
        or os.getenv("ES_ALLOW_MMAP")
        or ""
    ).strip()
    if resolved_es_allow_mmap:
        docker_args.extend(["-e", f"ES_ALLOW_MMAP={resolved_es_allow_mmap}"])
    resolved_timetick_ms = _resolve_milvus_timetick_ms(milvus_timetick_ms)
    if resolved_timetick_ms is not None:
        docker_args.extend(["-e", f"PROXY_TIMETICKINTERVAL={resolved_timetick_ms}"])
    docker_args.extend([
        "--mount",
        mount_spec,
        "-p",
        "127.0.0.1:0:6379",
        "-p",
        "127.0.0.1:0:9200",
        "-p",
        "127.0.0.1:0:19530",
        resolved_image,
    ])

    started = False
    try:
        res = _run_docker(docker_bin, docker_args, check=False, timeout=60.0)
        if res.returncode != 0:
            raise EphemeralBackendError(
                f"Failed to start ephemeral backend container {container_name}: "
                f"{(res.stderr or res.stdout).strip()}"
            )
        started = True

        deadline = time.monotonic() + max(5.0, float(startup_timeout))
        last_state = "unknown"
        while True:
            insp = _run_docker(
                docker_bin,
                [
                    "inspect",
                    "-f",
                    "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                    container_name,
                ],
                check=False,
                timeout=15.0,
            )
            last_state = insp.stdout.strip() if insp.returncode == 0 else "inspect_error"
            if last_state == "running healthy":
                break
            if any(
                bad in last_state
                for bad in ("exited", "dead", "running unhealthy")
            ) or time.monotonic() >= deadline:
                logs = _run_docker(
                    docker_bin, ["logs", "--tail", "40", container_name], check=False
                )
                detail = (logs.stdout + "\n" + logs.stderr).strip()
                raise EphemeralBackendError(
                    f"Ephemeral backend {container_name} failed to become healthy "
                    f"(state={last_state!r}):\n{detail}"
                )
            time.sleep(max(0.1, poll_interval))

        redis_port = _parse_docker_port(
            _run_docker(docker_bin, ["port", container_name, "6379/tcp"]).stdout,
            "6379/tcp",
        )
        es_port = _parse_docker_port(
            _run_docker(docker_bin, ["port", container_name, "9200/tcp"]).stdout,
            "9200/tcp",
        )
        milvus_port = _parse_docker_port(
            _run_docker(docker_bin, ["port", container_name, "19530/tcp"]).stdout,
            "19530/tcp",
        )
        yield EphemeralBackendEndpoints(
            container_name=container_name,
            redis_port=redis_port,
            es_port=es_port,
            milvus_port=milvus_port,
            data_dir=data_dir,
            volume_name=volume_name,
        )
    finally:
        if started:
            if keep_data:
                _run_docker(
                    docker_bin,
                    ["exec", container_name, "/usr/local/bin/bench-services", "flush"],
                    check=False,
                    timeout=45.0,
                )
                _run_docker(
                    docker_bin,
                    ["stop", "-t", "60", container_name],
                    check=False,
                    timeout=75.0,
                )
                _run_docker(
                    docker_bin,
                    ["rm", "-f", container_name],
                    check=False,
                    timeout=30.0,
                )
            else:
                _run_docker(
                    docker_bin,
                    ["rm", "-fv", container_name],
                    check=False,
                    timeout=45.0,
                )
        if not keep_data and volume_name:
            _run_docker(
                docker_bin,
                ["volume", "rm", "-f", volume_name],
                check=False,
                timeout=30.0,
            )
        if not keep_data and data_dir is not None and data_dir.exists():
            shutil.rmtree(data_dir, ignore_errors=True)
