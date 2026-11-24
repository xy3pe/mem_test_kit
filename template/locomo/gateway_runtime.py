"""Lifecycle for the LLM and Embedding Gateways used by one LoCoMo run."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from gateway.config import initialize_runtime as initialize_gateway_runtime
    from gateway.config import load_gateway_manifest
    from gateway.shared import atomic_write_json
except ModuleNotFoundError as exc:
    if exc.name != "gateway":
        raise
    from template.gateway.config import initialize_runtime as initialize_gateway_runtime
    from template.gateway.config import load_gateway_manifest
    from template.gateway.shared import atomic_write_json


DEFAULT_CACHE_PATH = (
    "/home/agent-memory/cache/memory_eval/locomo/llm-response-v1/cache.sqlite3"
)
CACHE_MODES = {"bypass", "read-only", "read-write", "read-write-required"}


@dataclass(frozen=True)
class LocomoGatewaySettings:
    llm_model: str
    embedding_model: str
    llm_upstream_url: str
    embedding_upstream_url: str
    llm_key_file: Path
    embedding_key_file: Path
    llm_gateway_url_override: str | None
    llm_gateway_manifest: Path | None
    llm_port: int
    embedding_port: int
    llm_concurrency: int
    llm_max_inflight_per_key: int
    llm_rpm_limit: int
    llm_rate_limit_cooldown_seconds: float
    llm_quota_reset_time: str
    llm_quota_reset_timezone: str
    llm_quota_fallback_probe_interval_seconds: float
    embedding_concurrency: int
    embedding_max_inflight_per_key: int
    embedding_rpm_limit: int
    embedding_tpm_limit: int
    embedding_rate_limit_scope: str
    embedding_rate_limit_cooldown_seconds: float
    cache_mode: str
    cache_path: str
    cache_reader_connections: int
    cache_writer_queue_size: int
    cache_zlib_level: int
    cache_busy_timeout_ms: int
    cache_write_wait_seconds: float
    startup_timeout_seconds: float

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str] | None = None,
    ) -> "LocomoGatewaySettings":
        values = os.environ if env is None else env
        llm_key_file = Path(_required(values, "LOCOMO_LLM_KEY_FILE")).expanduser()
        embedding_key_file = Path(
            _required(values, "LOCOMO_EMBED_KEY_FILE")
        ).expanduser()
        _validate_key_file(
            llm_key_file,
            "LOCOMO_LLM_KEY_FILE",
            minimum_keys=4,
        )
        _validate_key_file(embedding_key_file, "LOCOMO_EMBED_KEY_FILE")

        cache_mode = values.get(
            "LOCOMO_CACHE_MODE", "read-write-required"
        ).strip()
        if cache_mode not in CACHE_MODES:
            raise ValueError(
                "LOCOMO_CACHE_MODE must be bypass, read-only, read-write, "
                "or read-write-required"
            )
        rate_scope = values.get(
            "LOCOMO_EMBED_RATE_LIMIT_SCOPE", "per_token"
        ).strip()
        if rate_scope not in {"shared", "per_token"}:
            raise ValueError(
                "LOCOMO_EMBED_RATE_LIMIT_SCOPE must be shared or per_token"
            )
        cache_path = values.get("LOCOMO_CACHE_PATH", DEFAULT_CACHE_PATH).strip()
        cache_path = cache_path or DEFAULT_CACHE_PATH
        _validate_cache_path(cache_path)
        external_llm_url = values.get("LOCOMO_LLM_GATEWAY_URL", "").strip()
        external_manifest_raw = values.get(
            "LOCOMO_LLM_GATEWAY_MANIFEST", ""
        ).strip()
        external_manifest: Path | None = None
        if external_llm_url:
            _validate_http_url(external_llm_url, "LOCOMO_LLM_GATEWAY_URL")
            if not external_manifest_raw:
                raise ValueError(
                    "LOCOMO_LLM_GATEWAY_MANIFEST is required when "
                    "LOCOMO_LLM_GATEWAY_URL is set"
                )
            external_manifest = Path(external_manifest_raw).expanduser()
            _validate_private_file(
                external_manifest, "LOCOMO_LLM_GATEWAY_MANIFEST"
            )
        elif external_manifest_raw:
            raise ValueError(
                "LOCOMO_LLM_GATEWAY_MANIFEST requires "
                "LOCOMO_LLM_GATEWAY_URL"
            )

        return cls(
            llm_model=_required(values, "LOCOMO_LLM_MODEL"),
            embedding_model=_required(values, "LOCOMO_EMBED_MODEL"),
            llm_upstream_url=_url(values, "LOCOMO_LLM_UPSTREAM_URL"),
            embedding_upstream_url=_url(values, "LOCOMO_EMBED_UPSTREAM_URL"),
            llm_key_file=llm_key_file,
            embedding_key_file=embedding_key_file,
            llm_gateway_url_override=(
                external_llm_url.rstrip("/") if external_llm_url else None
            ),
            llm_gateway_manifest=external_manifest,
            llm_port=_positive_int(values, "LOCOMO_LLM_GATEWAY_PORT", 18959),
            embedding_port=_positive_int(
                values, "LOCOMO_EMBED_GATEWAY_PORT", 18960
            ),
            llm_concurrency=_positive_int(
                values, "LOCOMO_LLM_GLOBAL_CONCURRENCY", 20
            ),
            llm_max_inflight_per_key=_positive_int(
                values, "LOCOMO_LLM_MAX_INFLIGHT_PER_KEY", 10
            ),
            llm_rpm_limit=_positive_int(values, "LOCOMO_LLM_RPM_LIMIT", 60),
            llm_rate_limit_cooldown_seconds=_nonnegative_float(
                values, "LOCOMO_LLM_RATE_LIMIT_COOLDOWN_SECONDS", 60.0
            ),
            llm_quota_reset_time=values.get(
                "LOCOMO_LLM_QUOTA_RESET_TIME", "00:00"
            ).strip(),
            llm_quota_reset_timezone=values.get(
                "LOCOMO_LLM_QUOTA_RESET_TIMEZONE", "Asia/Shanghai"
            ).strip(),
            llm_quota_fallback_probe_interval_seconds=_positive_float(
                values,
                "LOCOMO_LLM_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS",
                3600.0,
            ),
            embedding_concurrency=_positive_int(
                values, "LOCOMO_EMBED_GLOBAL_CONCURRENCY", 128
            ),
            embedding_max_inflight_per_key=_positive_int(
                values, "LOCOMO_EMBED_MAX_INFLIGHT_PER_KEY", 64
            ),
            embedding_rpm_limit=_positive_int(
                values, "LOCOMO_EMBED_RPM_LIMIT", 2000
            ),
            embedding_tpm_limit=_positive_int(
                values, "LOCOMO_EMBED_TPM_LIMIT", 500000
            ),
            embedding_rate_limit_scope=rate_scope,
            embedding_rate_limit_cooldown_seconds=_nonnegative_float(
                values, "LOCOMO_EMBED_RATE_LIMIT_COOLDOWN_SECONDS", 30.0
            ),
            cache_mode=cache_mode,
            cache_path=cache_path,
            cache_reader_connections=_positive_int(
                values, "LOCOMO_CACHE_READER_CONNECTIONS", 2
            ),
            cache_writer_queue_size=_positive_int(
                values, "LOCOMO_CACHE_WRITER_QUEUE_SIZE", 2048
            ),
            cache_zlib_level=_bounded_int(
                values, "LOCOMO_CACHE_ZLIB_LEVEL", 3, minimum=0, maximum=9
            ),
            cache_busy_timeout_ms=_positive_int(
                values, "LOCOMO_CACHE_BUSY_TIMEOUT_MS", 5000
            ),
            cache_write_wait_seconds=_nonnegative_float(
                values, "LOCOMO_CACHE_WRITE_WAIT_SECONDS", 5.0
            ),
            startup_timeout_seconds=_positive_float(
                values, "LOCOMO_GATEWAY_STARTUP_TIMEOUT_SECONDS", 60.0
            ),
        )

    @property
    def llm_gateway_url(self) -> str:
        if self.llm_gateway_url_override is not None:
            return self.llm_gateway_url_override
        return f"http://127.0.0.1:{self.llm_port}"

    @property
    def uses_external_llm_gateway(self) -> bool:
        return self.llm_gateway_url_override is not None

    @property
    def embedding_gateway_url(self) -> str:
        return f"http://127.0.0.1:{self.embedding_port}"

    @property
    def llm_audit_path(self) -> Path | None:
        if self.llm_gateway_manifest is None:
            return None
        return self.llm_gateway_manifest.with_name("llm_gateway_audit.jsonl")

    @property
    def llm_endpoint(self) -> str:
        return _provider_endpoint(self.llm_upstream_url, "chat/completions")

    @property
    def embedding_endpoint(self) -> str:
        return _provider_endpoint(self.embedding_upstream_url, "embeddings")

    def prepare(self, runtime_dir: str | Path) -> dict[str, Any]:
        root = Path(runtime_dir).resolve()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        return initialize_gateway_runtime(
            runtime_dir=root,
            llm_key_file=self.llm_key_file,
            embedding_key_file=self.embedding_key_file,
            llm_port=self.llm_port,
            embedding_port=self.embedding_port,
            llm_concurrency=self.llm_concurrency,
            llm_max_inflight_per_key=self.llm_max_inflight_per_key,
            llm_rpm_limit=self.llm_rpm_limit,
            llm_rate_limit_cooldown_seconds=(
                self.llm_rate_limit_cooldown_seconds
            ),
            llm_upstream_url=self.llm_endpoint,
            llm_canonical_model_id=self.llm_model,
            llm_request_timeout_seconds=1800,
            llm_quota_reset_time=self.llm_quota_reset_time,
            llm_quota_reset_timezone=self.llm_quota_reset_timezone,
            llm_quota_fallback_probe_interval_seconds=(
                self.llm_quota_fallback_probe_interval_seconds
            ),
            embedding_concurrency=self.embedding_concurrency,
            embedding_max_inflight_per_key=(
                self.embedding_max_inflight_per_key
            ),
            embedding_rpm_limit=self.embedding_rpm_limit,
            embedding_tpm_limit=self.embedding_tpm_limit,
            embedding_rate_limit_scope=self.embedding_rate_limit_scope,
            embedding_rate_limit_cooldown_seconds=(
                self.embedding_rate_limit_cooldown_seconds
            ),
            llm_model=self.llm_model,
            cache_mode=self.cache_mode,
            cache_path=self.cache_path,
            cache_reader_connections=self.cache_reader_connections,
            cache_writer_queue_size=self.cache_writer_queue_size,
            cache_zlib_level=self.cache_zlib_level,
            cache_busy_timeout_ms=self.cache_busy_timeout_ms,
            cache_write_wait_seconds=self.cache_write_wait_seconds,
            shared_llm_manifest=self.llm_gateway_manifest,
        )


class LocomoGatewayRuntime:
    """Own only the two Gateway processes started for one LoCoMo run."""

    def __init__(
        self,
        *,
        settings: LocomoGatewaySettings,
        runtime_dir: str | Path,
    ) -> None:
        self.settings = settings
        self.runtime_dir = Path(runtime_dir).resolve()
        self._source_root = Path(__file__).resolve().parents[1]
        self._processes: dict[str, subprocess.Popen[bytes]] = {}
        self._log_handles: list[Any] = []
        self._manifest: dict[str, Any] | None = None
        self._metrics: dict[str, dict[str, Any]] = {}
        self._returncodes: dict[str, int | None] = {}

    @classmethod
    def from_environment(
        cls,
        *,
        runtime_dir: str | Path,
    ) -> "LocomoGatewayRuntime":
        return cls(
            settings=LocomoGatewaySettings.from_environment(),
            runtime_dir=runtime_dir,
        )

    def start(self) -> None:
        if self._processes:
            raise RuntimeError("LoCoMo Gateways are already started")
        self._manifest = self.settings.prepare(self.runtime_dir)
        providers = load_gateway_manifest(
            self.runtime_dir / "gateway-manifest.json"
        )
        commands = {
            "llm": [
                sys.executable,
                "-m",
                "gateway.llm_gateway",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.settings.llm_port),
                "--config",
                str(providers["llm"].config_file),
                "--manifest",
                str(self.runtime_dir / "gateway-manifest.json"),
                "--state-file",
                str(self.runtime_dir / "llm_gateway_state.json"),
                "--audit-jsonl",
                str(self.runtime_dir / "llm_gateway_audit.jsonl"),
                "--quota-probe-payload",
                str(self.runtime_dir / "llm-quota-probe.json"),
            ],
            "embedding": [
                sys.executable,
                "-m",
                "gateway.embedding_gateway",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.settings.embedding_port),
                "--upstream-url",
                self.settings.embedding_endpoint,
                "--config",
                str(providers["embedding"].config_file),
                "--manifest",
                str(self.runtime_dir / "gateway-manifest.json"),
                "--state-file",
                str(self.runtime_dir / "embedding_gateway_state.json"),
                "--audit-jsonl",
                str(self.runtime_dir / "embedding_gateway_audit.jsonl"),
            ],
        }
        if self.settings.uses_external_llm_gateway:
            commands.pop("llm")
        env = dict(os.environ)
        current_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(
            part
            for part in (str(self._source_root), current_pythonpath)
            if part
        )
        try:
            for name in commands:
                log_path = self.runtime_dir / f"{name}_gateway.log"
                handle = log_path.open("ab", buffering=0)
                os.chmod(log_path, 0o600)
                self._log_handles.append(handle)
                self._processes[name] = subprocess.Popen(
                    commands[name],
                    cwd=self._source_root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            self._wait_ready()
        except Exception:
            self.stop(drain=False)
            raise

    def collect_metrics(self) -> dict[str, dict[str, Any]]:
        self._metrics = {
            name: self._get_json(
                self._provider_url(name) + "/metrics",
                auth_provider=name,
            )
            for name in ("llm", "embedding")
        }
        return json.loads(json.dumps(self._metrics))

    def metrics(self) -> dict[str, dict[str, Any]]:
        return json.loads(json.dumps(self._metrics))

    def stop(self, *, drain: bool = True) -> dict[str, int | None]:
        if drain:
            for name in tuple(self._processes):
                process = self._processes[name]
                if process.poll() is not None:
                    continue
                try:
                    self._post_json(
                        self._provider_url(name)
                        + "/admin/drain?timeout_seconds=30",
                        auth_provider=name,
                        payload=b"",
                    )
                except (OSError, ValueError, urllib.error.URLError):
                    pass
        for process in self._processes.values():
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
        for name, process in self._processes.items():
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            self._returncodes[name] = process.returncode
        for handle in self._log_handles:
            handle.close()
        self._log_handles.clear()
        self._processes.clear()
        return dict(self._returncodes)

    def write_summary(self, path: str | Path) -> None:
        payload = {
            "schema_version": 1,
            "runtime_dir": str(self.runtime_dir),
            "llm": {
                "model": self.settings.llm_model,
                "url": self.settings.llm_gateway_url,
                "upstream_url": self.settings.llm_endpoint,
                "managed_by_run": not self.settings.uses_external_llm_gateway,
                "configured_concurrency": self.settings.llm_concurrency,
                "configured_max_inflight_per_key": (
                    self.settings.llm_max_inflight_per_key
                ),
                "cache_mode": self.settings.cache_mode,
                "cache_path": self.settings.cache_path,
                "returncode": self._returncodes.get("llm"),
                "metrics": self._metrics.get("llm", {}),
            },
            "embedding": {
                "model": self.settings.embedding_model,
                "url": self.settings.embedding_gateway_url,
                "upstream_url": self.settings.embedding_endpoint,
                "configured_concurrency": self.settings.embedding_concurrency,
                "configured_max_inflight_per_key": (
                    self.settings.embedding_max_inflight_per_key
                ),
                "returncode": self._returncodes.get("embedding"),
                "metrics": self._metrics.get("embedding", {}),
            },
        }
        destination = Path(path).resolve()
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write_json(destination, payload, mode=0o600)

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + self.settings.startup_timeout_seconds
        pending = {"llm", "embedding"}
        while pending and time.monotonic() < deadline:
            for name in tuple(pending):
                process = self._processes.get(name)
                if process is not None and process.poll() is not None:
                    raise RuntimeError(
                        f"LoCoMo {name} Gateway exited during startup "
                        f"with code {process.returncode}; see "
                        f"{self.runtime_dir / f'{name}_gateway.log'}"
                    )
                if self._health(self._provider_url(name)):
                    pending.remove(name)
            if pending:
                time.sleep(0.1)
        if pending:
            raise TimeoutError(
                "LoCoMo Gateway health check timed out: "
                + ", ".join(sorted(pending))
            )

    def _provider_url(self, name: str) -> str:
        if name == "llm":
            return self.settings.llm_gateway_url
        if name == "embedding":
            return self.settings.embedding_gateway_url
        raise ValueError(f"unknown Gateway provider: {name}")

    def _health(self, url: str) -> bool:
        try:
            payload = self._get_json(url + "/health", auth_provider=None)
        except (OSError, ValueError, urllib.error.URLError):
            return False
        return payload.get("ready") is True

    def _get_json(
        self,
        url: str,
        *,
        auth_provider: str | None,
    ) -> dict[str, Any]:
        headers = (
            self._auth_headers(auth_provider)
            if auth_provider is not None
            else {}
        )
        request = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)

    def _post_json(
        self,
        url: str,
        *,
        auth_provider: str,
        payload: bytes,
    ) -> dict[str, Any]:
        headers = self._auth_headers(auth_provider)
        headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            url,
            data=payload,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=35) as response:
            return json.load(response)

    def _auth_headers(self, provider_name: str) -> dict[str, str]:
        if self._manifest is None:
            raise RuntimeError("LoCoMo Gateway manifest is not initialized")
        manifest_path = self.runtime_dir / "gateway-manifest.json"
        if (
            provider_name == "llm"
            and self.settings.llm_gateway_manifest is not None
        ):
            manifest_path = self.settings.llm_gateway_manifest
        provider = load_gateway_manifest(manifest_path)[provider_name]
        return {"Authorization": f"Bearer {provider.local_tokens[0]}"}


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ValueError(f"missing required environment variable: {name}")
    return value


def _url(env: Mapping[str, str], name: str) -> str:
    value = _required(env, name).rstrip("/")
    if not value.startswith(("http://", "https://")):
        raise ValueError(f"{name} must be an HTTP(S) URL")
    return value


def _provider_endpoint(base_url: str, relative_path: str) -> str:
    base = base_url.rstrip("/")
    suffix = "/" + relative_path.strip("/")
    if base.endswith(suffix):
        return base
    if base.endswith("/v1"):
        return base + suffix
    return base + "/v1" + suffix


def _positive_int(
    env: Mapping[str, str],
    name: str,
    default: int,
) -> int:
    raw = env.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _bounded_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    raw = env.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _positive_float(
    env: Mapping[str, str],
    name: str,
    default: float,
) -> float:
    value = _nonnegative_float(env, name, default)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _nonnegative_float(
    env: Mapping[str, str],
    name: str,
    default: float,
) -> float:
    raw = env.get(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _validate_cache_path(path: str) -> None:
    if "longmemeval" in Path(path).parts:
        raise ValueError("LOCOMO_CACHE_PATH must not point at a LongMemEval cache")


def _validate_http_url(value: str, name: str) -> None:
    if not value.startswith(("http://", "https://")):
        raise ValueError(f"{name} must be an HTTP(S) URL")


def _validate_private_file(path: Path, name: str) -> None:
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ValueError(f"{name} does not exist or is unreadable: {path}") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{name} must be a regular file")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError(f"{name} must not be group/world accessible")


def _validate_key_file(
    path: Path,
    name: str,
    *,
    minimum_keys: int = 1,
) -> None:
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ValueError(f"{name} does not exist or is unreadable: {path}") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{name} must be a regular file")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError(f"{name} must not be group/world accessible")
    keys = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(keys) < minimum_keys:
        raise ValueError(
            f"{name} must contain at least {minimum_keys} keys"
        )
    if len(keys) != len(set(keys)):
        raise ValueError(f"{name} contains duplicate keys")
