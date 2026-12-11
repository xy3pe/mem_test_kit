"""Gateway config loaders, hot-reload watcher, and runtime bootstrap CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mem_eval_gateway.shared import atomic_write_json, read_json_file

from .schema import (
    DEFAULT_CACHE_PATH,
    CacheInitOptions,
    ConfigError,
    EmbeddingGatewayConfig,
    EmbeddingInitOptions,
    GatewayManifestProvider,
    LLMGatewayConfig,
    LLMInitOptions,
    RuntimeInitSpec,
    bounded_int,
    nonempty_string,
    nonnegative_float,
    parse_embedding_config,
    parse_gateway_manifest,
    parse_llm_config,
    positive_float,
    positive_int,
    validate_llm_url,
    validate_reset_time,
)

LOGGER = logging.getLogger(__name__)


def load_llm_config(path: str | Path) -> LLMGatewayConfig:
    """Read and validate an LLM Gateway JSON config file."""
    try:
        return parse_llm_config(read_json_file(path))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read LLM gateway config: {exc}") from exc


def load_embedding_config(path: str | Path) -> EmbeddingGatewayConfig:
    """Read and validate an embedding/rerank Gateway JSON config file."""
    try:
        return parse_embedding_config(read_json_file(path))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read embedding gateway config: {exc}") from exc


def load_gateway_manifest(path: str | Path) -> dict[str, GatewayManifestProvider]:
    """Read and validate a gateway-manifest.json file."""
    try:
        raw = read_json_file(path)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read gateway manifest: {exc}") from exc
    return parse_gateway_manifest(raw)


@dataclass(frozen=True)
class HotReloadOptions:
    """Lifecycle options for HotReloadWatcher."""

    stop_event: threading.Event = field(default_factory=threading.Event)
    interval_seconds: float = 5.0


class HotReloadWatcher:
    """File-stat poller enforcing strictly increasing config revisions."""

    def __init__(
        self,
        path: str | Path,
        loader: Callable[[str | Path], Any],
        on_change: Callable[[Any], None],
        *,
        options: HotReloadOptions | None = None,
    ) -> None:
        resolved = options or HotReloadOptions()
        self.path = Path(path)
        self.loader = loader
        self.on_change = on_change
        self.stop_event = resolved.stop_event
        self.interval_seconds = resolved.interval_seconds
        self.applied_revision = 0
        self.reload_successes = 0
        self.reload_failures = 0
        self.last_error: str | None = None
        self.last_reload_at: float | None = None
        self._last_signature: tuple[int, int] | None = None

    def poll_once(self) -> bool:
        """Check file mtime/size and apply strictly newer config revisions."""
        try:
            stat = self.path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            if signature == self._last_signature:
                return False
            config = self.loader(self.path)
            if config.revision <= self.applied_revision:
                raise ConfigError("config revision must strictly increase")
            self.on_change(config)
            self.applied_revision = config.revision
            self.reload_successes += 1
            self.last_reload_at = time.time()
            self.last_error = None
            self._last_signature = signature
            return True
        except Exception as exc:  # noqa: BLE001
            self.reload_failures += 1
            self.last_error = str(exc)
            LOGGER.warning("Gateway config reload failed for %s: %s", self.path, exc)
            return False

    def run(self) -> None:
        """Continuously poll until stop_event is set."""
        while not self.stop_event.wait(self.interval_seconds):
            self.poll_once()

    def snapshot(self) -> dict[str, Any]:
        """Return non-sensitive hot-reload telemetry."""
        return {
            "applied_revision": self.applied_revision,
            "reload_successes": self.reload_successes,
            "reload_failures": self.reload_failures,
            "last_reload_at": self.last_reload_at,
            "last_error": self.last_error,
        }


def _read_keys(path: str | Path) -> list[str]:
    try:
        values = [
            line.strip()
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError as exc:
        raise ConfigError(f"cannot read key file: {exc}") from exc
    if not values:
        raise ConfigError(f"key file is empty: {path}")
    if len(values) != len(set(values)):
        raise ConfigError(f"key file contains duplicates: {path}")
    return values


def _credential_id(secret: str) -> str:
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]
    return f"key-{digest}"


def _manifest_provider_payload(provider: GatewayManifestProvider) -> dict[str, Any]:
    return {
        "config_file": str(provider.config_file),
        "url": provider.url,
        "pid_file": str(provider.pid_file),
        "log_file": str(provider.log_file),
        "local_tokens": list(provider.local_tokens),
    }


def _build_llm_payload(llm: LLMInitOptions, cache: CacheInitOptions) -> dict[str, Any]:
    llm_keys = _read_keys(llm.key_file)
    model_name = nonempty_string(llm.model, "llm_model")
    canonical_id = nonempty_string(llm.canonical_model_id, "llm_canonical_model_id")
    timeout = positive_float(llm.request_timeout_seconds, "llm_request_timeout_seconds")
    return {
        "schema_version": 3,
        "revision": 1,
        "model_routes": {model_name: canonical_id},
        "upstreams": [
            {
                "id": "primary",
                "url": validate_llm_url(llm.upstream_url, "llm_upstream_url"),
                "model": model_name,
                "canonical_model_id": canonical_id,
                "request_timeout_seconds": timeout,
            }
        ],
        "credentials": [
            {
                "id": _credential_id(secret),
                "api_key": secret,
                "upstream_id": "primary",
                "max_inflight": positive_int(llm.max_inflight_per_key, "llm_max_inflight_per_key"),
            }
            for secret in llm_keys
        ],
        "max_upstream_concurrency": positive_int(llm.concurrency, "llm_concurrency"),
        "rpm_limit": positive_int(llm.rpm_limit, "llm_rpm_limit"),
        "rate_limit_cooldown_seconds": nonnegative_float(
            llm.rate_limit_cooldown_seconds,
            "llm_rate_limit_cooldown_seconds",
        ),
        "request_timeout_seconds": timeout,
        "quota_reset_time": validate_reset_time(llm.quota_reset_time),
        "quota_reset_timezone": llm.quota_reset_timezone,
        "quota_fallback_probe_interval_seconds": positive_float(
            llm.quota_fallback_probe_interval_seconds,
            "llm_quota_fallback_probe_interval_seconds",
        ),
        "cache_mode": cache.mode,
        "cache_path": nonempty_string(cache.path, "llm_cache_path"),
        "cache_reader_connections": bounded_int(
            cache.reader_connections,
            "llm_cache_reader_connections",
            1,
            32,
        ),
        "cache_writer_queue_size": positive_int(
            cache.writer_queue_size,
            "llm_cache_writer_queue_size",
        ),
        "cache_zlib_level": bounded_int(cache.zlib_level, "llm_cache_zlib_level", 0, 9),
        "cache_busy_timeout_ms": positive_int(cache.busy_timeout_ms, "llm_cache_busy_timeout_ms"),
        "cache_write_wait_seconds": nonnegative_float(
            cache.write_wait_seconds,
            "llm_cache_write_wait_seconds",
        ),
    }


def _build_embedding_payload(embedding: EmbeddingInitOptions) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "revision": 1,
        "api_keys": _read_keys(embedding.key_file),
        "max_upstream_concurrency": positive_int(embedding.concurrency, "embedding_concurrency"),
        "max_inflight_per_key": positive_int(
            embedding.max_inflight_per_key,
            "embedding_max_inflight_per_key",
        ),
        "rpm_limit": positive_int(embedding.rpm_limit, "embedding_rpm_limit"),
        "tpm_limit": positive_int(embedding.tpm_limit, "embedding_tpm_limit"),
        "rate_limit_scope": embedding.rate_limit_scope,
        "rate_limit_cooldown_seconds": nonnegative_float(
            embedding.rate_limit_cooldown_seconds,
            "embedding_rate_limit_cooldown_seconds",
        ),
    }


def initialize_runtime(spec: RuntimeInitSpec) -> dict[str, Any]:
    """Generate strict LLM, embedding, probe, and manifest files without overwriting."""
    root = Path(spec.runtime_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "llm": root / "llm-gateway.json",
        "embedding": root / "embedding-gateway.json",
        "manifest": root / "gateway-manifest.json",
        "probe": root / "llm-quota-probe.json",
    }
    owned_files = [
        path for name, path in files.items() if spec.llm.shared_manifest is None or name != "llm"
    ]
    existing = [str(path) for path in owned_files if path.exists()]
    if existing:
        raise ConfigError(f"gateway runtime already initialized: {existing[0]}")

    llm_model_name = nonempty_string(spec.llm.model, "llm_model")
    llm_payload: dict[str, Any] | None = None
    if spec.llm.shared_manifest is None:
        llm_payload = _build_llm_payload(spec.llm, spec.cache)
        parse_llm_config(llm_payload)
    embedding_payload = _build_embedding_payload(spec.embedding)
    parse_embedding_config(embedding_payload)

    llm_manifest = (
        _manifest_provider_payload(load_gateway_manifest(spec.llm.shared_manifest)["llm"])
        if spec.llm.shared_manifest is not None
        else {
            "config_file": str(files["llm"]),
            "url": f"http://127.0.0.1:{int(spec.llm.port)}",
            "pid_file": str(root / "llm_gateway.pid"),
            "log_file": str(root / "llm_gateway.log"),
            "local_tokens": ["mem-eval-extract", "mem-eval-qa"],
        }
    )
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "providers": {
            "llm": llm_manifest,
            "embedding": {
                "config_file": str(files["embedding"]),
                "url": f"http://127.0.0.1:{int(spec.embedding.port)}",
                "pid_file": str(root / "embedding_gateway.pid"),
                "log_file": str(root / "embedding_gateway.log"),
                "local_tokens": ["mem-eval-local"],
            },
        },
    }
    probe_payload = {
        "model": llm_model_name,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 1,
        "temperature": 0,
    }
    if llm_payload is not None:
        atomic_write_json(files["llm"], llm_payload)
    atomic_write_json(files["embedding"], embedding_payload)
    atomic_write_json(files["probe"], probe_payload)
    atomic_write_json(files["manifest"], manifest)
    return manifest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    init = subparsers.add_parser("init")
    init.add_argument("--runtime-dir", required=True)
    init.add_argument("--llm-key-file", required=True)
    init.add_argument("--embedding-key-file", required=True)
    init.add_argument("--llm-port", type=int, required=True)
    init.add_argument("--embedding-port", type=int, required=True)
    init.add_argument("--llm-concurrency", type=int, required=True)
    init.add_argument("--llm-max-inflight-per-key", type=int, required=True)
    init.add_argument("--llm-rpm-limit", type=int, required=True)
    init.add_argument("--llm-rate-limit-cooldown-seconds", type=float, required=True)
    init.add_argument("--llm-upstream-url", required=True)
    init.add_argument("--llm-canonical-model-id", required=True)
    init.add_argument("--llm-request-timeout-seconds", type=float, required=True)
    init.add_argument("--llm-quota-reset-time", required=True)
    init.add_argument("--llm-quota-reset-timezone", required=True)
    init.add_argument("--llm-quota-fallback-probe-interval-seconds", type=float, required=True)
    init.add_argument("--llm-model", required=True)
    init.add_argument("--cache-mode", default="read-write")
    init.add_argument("--cache-path", default=DEFAULT_CACHE_PATH)
    init.add_argument("--cache-reader-connections", type=int, default=2)
    init.add_argument("--cache-writer-queue-size", type=int, default=2048)
    init.add_argument("--cache-zlib-level", type=int, default=3)
    init.add_argument("--cache-busy-timeout-ms", type=int, default=5000)
    init.add_argument("--cache-write-wait-seconds", type=float, default=5.0)
    init.add_argument("--embedding-concurrency", type=int, required=True)
    init.add_argument("--embedding-max-inflight-per-key", type=int, required=True)
    init.add_argument("--embedding-rpm-limit", type=int, required=True)
    init.add_argument("--embedding-tpm-limit", type=int, required=True)
    init.add_argument("--embedding-rate-limit-scope", required=True)
    init.add_argument("--embedding-rate-limit-cooldown-seconds", type=float, required=True)
    return parser


def _spec_from_args(args: argparse.Namespace) -> RuntimeInitSpec:
    return RuntimeInitSpec(
        runtime_dir=args.runtime_dir,
        llm=LLMInitOptions(
            key_file=args.llm_key_file,
            port=args.llm_port,
            concurrency=args.llm_concurrency,
            max_inflight_per_key=args.llm_max_inflight_per_key,
            rpm_limit=args.llm_rpm_limit,
            rate_limit_cooldown_seconds=args.llm_rate_limit_cooldown_seconds,
            upstream_url=args.llm_upstream_url,
            canonical_model_id=args.llm_canonical_model_id,
            request_timeout_seconds=args.llm_request_timeout_seconds,
            quota_reset_time=args.llm_quota_reset_time,
            quota_reset_timezone=args.llm_quota_reset_timezone,
            quota_fallback_probe_interval_seconds=args.llm_quota_fallback_probe_interval_seconds,
            model=args.llm_model,
        ),
        embedding=EmbeddingInitOptions(
            key_file=args.embedding_key_file,
            port=args.embedding_port,
            concurrency=args.embedding_concurrency,
            max_inflight_per_key=args.embedding_max_inflight_per_key,
            rpm_limit=args.embedding_rpm_limit,
            tpm_limit=args.embedding_tpm_limit,
            rate_limit_scope=args.embedding_rate_limit_scope,
            rate_limit_cooldown_seconds=args.embedding_rate_limit_cooldown_seconds,
        ),
        cache=CacheInitOptions(
            mode=args.cache_mode,
            path=args.cache_path,
            reader_connections=args.cache_reader_connections,
            writer_queue_size=args.cache_writer_queue_size,
            zlib_level=args.cache_zlib_level,
            busy_timeout_ms=args.cache_busy_timeout_ms,
            write_wait_seconds=args.cache_write_wait_seconds,
        ),
    )


def main() -> int:
    """CLI entrypoint for initializing a Gateway runtime directory."""
    args = _parser().parse_args()
    try:
        if args.command == "init":
            initialize_runtime(_spec_from_args(args))
            sys.stdout.write("INITIALIZED gateway runtime config\n")
            return 0
    except ConfigError as exc:
        sys.stderr.write(f"gateway config error: {exc}\n")
        return 2
    return 2
