"""Own the loopback Agent Memory MCP service processes for one canonical task."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MCP_HOST_ENTRYPOINT = Path(__file__).resolve().with_name("host.py")


@dataclass
class _Service:
    process: subprocess.Popen[bytes]
    endpoint: str
    token: str
    attribution_key: str
    connection: Path
    lifetime_fd: int
    users: int = 0

    def close(self) -> None:
        os.close(self.lifetime_fd)
        self.connection.unlink(missing_ok=True)
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class TaskMemoryServices:
    """Manage resident loopback MCP server subprocesses scoped per history allocation."""

    def __init__(
        self,
        root: Path,
        memory_config: Path,
        workers: int,
        entrypoint: Path | None = None,
    ) -> None:
        self.root = Path(root) / "runtime" / "mcp"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.profile = json.loads(Path(memory_config).read_bytes())["memory_api"]
        self.profile["globals"].pop("add_infer", None)
        self.workers = workers
        self.entrypoint = (
            Path(entrypoint) if entrypoint is not None else DEFAULT_MCP_HOST_ENTRYPOINT
        )
        repo_root = Path(__file__).resolve().parents[2]
        self.dependencies = str(
            Path(os.environ.get("MINI8_MCP_DEPS") or (repo_root / "work" / "mcp-deps")).resolve()
        )
        self.services: dict[str, _Service] = {}
        self.lock = threading.Lock()

    def _start(self, key: str, env: Mapping[str, str], scope: Mapping[str, Any]) -> _Service:
        folder = self.root / key
        folder.mkdir(exist_ok=True, mode=0o700)
        token = secrets.token_urlsafe(32)
        attribution_key = secrets.token_urlsafe(32)
        actor = {"org": scope["org"], "user": scope["user"]}
        security = {
            "default": {
                "target": "standard",
                "params": {
                    "authenticator": {
                        "target": "dev",
                        "params": {"identities": {token: {"actor": actor, "role": "user"}}},
                    }
                },
            }
        }
        config = {"memory_api": {**self.profile, "security": security}}
        transport = self.profile["globals"].get("evaluation_mcp_transport", "streamable-http")
        auth = self.profile["globals"].get("evaluation_mcp_auth", "required")
        if transport not in ("streamable-http", "stdio") or auth not in ("required", "dev"):
            raise ValueError("MCP 传输或认证方式无效")

        child_env = {
            **env,
            "MINI8_MCP_SERVICE_DIR": str(folder),
            "MCP_HOST": "127.0.0.1",
            "MCP_TRANSPORT": transport,
            "MINI8_MCP_ATTRIBUTION_KEY": attribution_key,
            "JIUWEN_MEMORY_MCP_AUTH_MODE": auth,
            "PYTHONPATH": os.pathsep.join(
                part for part in (env.get("PYTHONPATH", ""), self.dependencies) if part
            ),
        }
        if transport == "stdio":
            child_env["AGENT_MEMORY_API_KEY"] = token

        with (
            socket.socket() as sock,
            tempfile.TemporaryFile() as config_fd,
            (folder / "service.log").open("ab") as log,
        ):
            sock.bind(("127.0.0.1", 0))
            host, port = sock.getsockname()
            child_env["MCP_PORT"] = str(port)
            config_fd.write(json.dumps(config).encode("utf-8"))
            config_fd.seek(0)
            read_fd, write_fd = os.pipe()
            try:
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-B",
                        str(self.entrypoint),
                        str(sock.fileno()),
                        str(config_fd.fileno()),
                        str(read_fd),
                    ],
                    env=child_env,
                    pass_fds=(sock.fileno(), config_fd.fileno(), read_fd),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            except BaseException:
                os.close(write_fd)
                raise
            finally:
                os.close(read_fd)

        endpoint = f"stdio://{host}:{port}" if transport == "stdio" else f"http://{host}:{port}/mcp"
        connection = folder / "connection.json"
        service = _Service(proc, endpoint, token, attribution_key, connection, write_fd)
        try:
            deadline = time.monotonic() + 180.0
            while True:
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(f"MCP 服务启动失败，详见 {folder / 'service.log'}")
                try:
                    with socket.create_connection((host, port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.15)
            fd = os.open(connection, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"endpoint": endpoint, "bearer": token, "scope": scope}, handle)
            (folder / "endpoint.json").write_text(
                json.dumps({"endpoint": endpoint, "scope": scope}), encoding="utf-8"
            )
            return service
        except BaseException:
            service.close()
            raise

    @contextmanager
    def worker(self, job: Any, env: dict[str, str], history_path: Path) -> Iterator[None]:
        """Ensure an active MCP server for ``job`` and inject connection vars into ``env``."""
        key = hashlib.sha256(env["ES_FULLTEXT_INDEX"].encode()).hexdigest()[:24]
        with self.lock:
            service = self.services.get(key)
            if service is None:
                if len(self.services) >= self.workers:
                    idle = next((k for k, v in self.services.items() if not v.users), None)
                    if idle is not None:
                        self.services.pop(idle).close()
                scope = json.loads(Path(history_path).read_bytes())["runtime_scope"]
                service = self._start(key, env, scope)
                self.services[key] = service
            if service.process.poll() is not None:
                raise RuntimeError("MCP 服务意外退出")
            service.users += 1
        env.update(
            MINI8_MCP_URL=service.endpoint,
            MINI8_MCP_TOKEN=service.token,
            MINI8_MCP_ATTRIBUTION_KEY=service.attribution_key,
            MINI8_MCP_JOB=job.job_id,
            MINI8_MCP_KIND=job.kind,
            MINI8_MCP_SERVICE_DIR=str(service.connection.parent),
            MINI8_MCP_PID=str(service.process.pid),
        )
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (env.get("PYTHONPATH", ""), self.dependencies) if part
        )
        try:
            yield
        finally:
            with self.lock:
                service.users -= 1

    def close(self) -> None:
        """Terminate and clean up all managed MCP service processes."""
        for service in self.services.values():
            service.close()
        self.services.clear()


__all__ = ["DEFAULT_MCP_HOST_ENTRYPOINT", "TaskMemoryServices"]
