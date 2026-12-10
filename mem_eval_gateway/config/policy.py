"""Gateway operational policy helpers: status, config publish, scaling, drain."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from mem_eval_gateway.shared import atomic_write_json, read_json_file

from .loader import load_embedding_config, load_llm_config
from .schema import (
    ConfigError,
    GatewayManifestProvider,
    canonical_model_id_has_version_anchor,
)


def cache_config_signature(config: Any) -> tuple[Any, ...] | None:
    """Return immutable cache configuration signature for a loaded provider config."""
    if not hasattr(config, "cache_mode"):
        return None
    return (
        config.cache_mode,
        config.cache_path,
        config.cache_reader_connections,
        config.cache_writer_queue_size,
        config.cache_zlib_level,
        config.cache_busy_timeout_ms,
        config.cache_write_wait_seconds,
    )


def unversioned_canonical_models(config: Any) -> list[str]:
    """Return sorted canonical_model_id values that lack an explicit version/date anchor."""
    return sorted(
        {
            upstream.canonical_model_id
            for upstream in getattr(config, "upstreams", ())
            if not canonical_model_id_has_version_anchor(upstream.canonical_model_id)
        }
    )


def _request_json(
    method: str,
    url: str,
    *,
    token: str = "",
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(timeout=timeout) as client:
        response = client.request(method, url, headers=headers)
    try:
        payload = response.json()
    except ValueError:
        payload = {"error": {"message": response.text[:500]}}
    if not isinstance(payload, dict):
        payload = {"error": {"message": "Gateway returned non-object JSON"}}
    return response.status_code, payload


def gateway_status(
    providers: Mapping[str, GatewayManifestProvider],
    targets: tuple[str, ...],
) -> dict[str, Any]:
    """Query /health and /metrics for the requested Gateway manifest providers."""
    result: dict[str, Any] = {}
    for name in targets:
        provider = providers[name]
        try:
            health_status, health = _request_json("GET", f"{provider.url}/health")
            metrics_status, metrics = _request_json(
                "GET",
                f"{provider.url}/metrics",
                token=provider.local_tokens[0],
            )
            result[name] = {
                "url": provider.url,
                "health_http_status": health_status,
                "metrics_http_status": metrics_status,
                "health": health,
                "metrics": metrics,
            }
        except httpx.HTTPError as exc:
            result[name] = {
                "url": provider.url,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
    return result


def wait_for_revision(
    provider: GatewayManifestProvider,
    revision: int,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Poll /health until the running Gateway reports the target config revision."""
    deadline = time.monotonic() + timeout_seconds
    last: dict[str, Any] = {}
    while True:
        try:
            status, last = _request_json("GET", f"{provider.url}/health")
            if status == 200 and last.get("revision") == revision:
                return last
        except httpx.HTTPError as exc:
            last = {"error_type": type(exc).__name__, "error": str(exc)}
        if time.monotonic() >= deadline:
            raise ConfigError(
                f"revision {revision} was not applied within {timeout_seconds}s: {last}"
            )
        time.sleep(0.05)


def publish_provider_config(
    provider: GatewayManifestProvider,
    candidate_file: str | Path,
) -> tuple[int, dict[str, Any]]:
    """Atomically publish a strictly newer validated config file under file lock."""
    raw = read_json_file(candidate_file)
    if not isinstance(raw, dict):
        raise ConfigError("candidate config must be a JSON object")
    expected = load_llm_config if provider.name == "llm" else load_embedding_config
    candidate = expected(candidate_file)

    destination = provider.config_file
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_suffix(destination.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        if destination.exists():
            current = expected(destination)
            if candidate.revision <= current.revision:
                raise ConfigError(
                    f"config revision must increase: current={current.revision} "
                    f"candidate={candidate.revision}"
                )
        atomic_write_json(destination, raw)
    return candidate.revision, raw


def _validate_candidate_payload(provider_name: str, payload: dict[str, Any]) -> None:
    loader = load_llm_config if provider_name == "llm" else load_embedding_config
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".json",
        delete=False,
        encoding="utf-8",
    ) as candidate:
        json.dump(payload, candidate)
        candidate_path = Path(candidate.name)
    try:
        loader(candidate_path)
    finally:
        candidate_path.unlink(missing_ok=True)


def scale_provider_concurrency(
    provider: GatewayManifestProvider,
    max_upstream_concurrency: int,
) -> tuple[int, dict[str, Any]]:
    """Bump revision and hot-update max_upstream_concurrency atomically."""
    if max_upstream_concurrency <= 0:
        raise ConfigError("max_upstream_concurrency must be positive")
    expected = load_llm_config if provider.name == "llm" else load_embedding_config
    destination = provider.config_file
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_suffix(destination.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = expected(destination)
        raw = read_json_file(destination)
        if not isinstance(raw, dict):
            raise ConfigError("published config must be a JSON object")
        raw["max_upstream_concurrency"] = max_upstream_concurrency
        raw["revision"] = current.revision + 1
        _validate_candidate_payload(provider.name, raw)
        atomic_write_json(destination, raw)
    return int(raw["revision"]), raw


def drain_gateways(
    providers: Mapping[str, GatewayManifestProvider],
    targets: tuple[str, ...],
    timeout_seconds: float,
) -> dict[str, Any]:
    """Send POST /admin/drain to each targeted Gateway provider."""
    results: dict[str, Any] = {}
    for name in targets:
        provider = providers[name]
        try:
            status, payload = _request_json(
                "POST",
                f"{provider.url}/admin/drain?timeout_seconds={timeout_seconds:g}",
                token=provider.local_tokens[0],
                timeout=timeout_seconds + 5.0,
            )
            results[name] = {"http_status": status, **payload}
        except httpx.HTTPError as exc:
            results[name] = {
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
    return results
