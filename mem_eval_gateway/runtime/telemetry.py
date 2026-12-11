"""Structured JSONL audit logging and runtime telemetry snapshot builders."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mem_eval_gateway.cache import CachedResponse, CacheRequestIdentity
from mem_eval_gateway.config import unversioned_canonical_models
from mem_eval_gateway.shared import (
    CACHE_PROFILE_HEADER,
    CORRELATION_ID_HEADER,
    filtered_response_headers,
    opaque_sha256,
    request_stage,
)

from .models import ForwardResult, KeyRecord, TokenUsage

if TYPE_CHECKING:
    from .forwarder import GatewayRuntime


def usage_from_body(body: bytes) -> dict[str, Any]:
    """Extract optional OpenAI-style usage dict from a JSON response body."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    usage = payload.get("usage") if isinstance(payload, dict) else None
    return dict(usage) if isinstance(usage, Mapping) else {}


class AuditLog:
    """Thread-safe JSONL audit writer for non-sensitive Gateway telemetry."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, row: Mapping[str, Any]) -> None:
        """Append one timestamped JSONL event."""
        payload = {"timestamp": time.time(), **dict(row)}
        with self._lock, self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


@dataclass(frozen=True)
class ProxyAuditContext:
    """Inputs needed to construct a proxy_request audit row."""

    headers: Mapping[str, str]
    record: KeyRecord
    status_code: int
    upstream_body: bytes
    response_body: bytes
    admission_ms: float
    upstream_ms: float
    cache_status: str
    cache_action: str
    cache_key_sha256: str
    cache_write_rejected: str | None
    usage: Mapping[str, Any]


def build_proxy_audit_row(ctx: ProxyAuditContext) -> dict[str, Any]:
    """Construct a structured non-sensitive proxy_request audit row."""
    row: dict[str, Any] = {
        "event": "proxy_request",
        "status": ctx.status_code,
        "stage": request_stage(ctx.headers),
        "correlation_sha256": opaque_sha256(ctx.headers.get(CORRELATION_ID_HEADER, "")),
        "cache_profile_sha256": opaque_sha256(ctx.headers.get(CACHE_PROFILE_HEADER, "")),
        "key_id": ctx.record.opaque_id,
        "key_state": ctx.record.state.value,
        "upstream_id": ctx.record.upstream.id if ctx.record.upstream is not None else None,
        "provider_model": ctx.record.upstream.model if ctx.record.upstream is not None else None,
        "canonical_model_id": (
            ctx.record.upstream.canonical_model_id if ctx.record.upstream is not None else None
        ),
        "admission_wait_ms": ctx.admission_ms,
        "upstream_elapsed_ms": ctx.upstream_ms,
        "scheduler_reason": "least_inflight_round_robin",
        "cache_status": ctx.cache_status,
        "cache_action": ctx.cache_action,
        "usage": dict(ctx.usage),
    }
    if ctx.cache_key_sha256:
        row["cache_key_sha256"] = ctx.cache_key_sha256
    if ctx.cache_write_rejected is not None:
        row["cache_write_rejected"] = ctx.cache_write_rejected
    if not 200 <= ctx.status_code < 300:
        row["upstream_request_body"] = ctx.upstream_body.decode("utf-8", errors="replace")
        row["upstream_error_body"] = ctx.response_body.decode("utf-8", errors="replace")
    return row


def build_cache_hit_audit_row(
    *,
    headers: Mapping[str, str],
    identity: CacheRequestIdentity,
    cached: CachedResponse,
    cache_action: str,
) -> dict[str, Any]:
    """Construct a structured non-sensitive proxy_cache_hit audit row."""
    return {
        "event": "proxy_cache_hit",
        "status": 200,
        "stage": request_stage(headers),
        "correlation_sha256": opaque_sha256(headers.get(CORRELATION_ID_HEADER, "")),
        "cache_profile_sha256": opaque_sha256(headers.get(CACHE_PROFILE_HEADER, "")),
        "cache_key_sha256": identity.cache_key.hex(),
        "cache_status": "hit",
        "cache_action": cache_action,
        "canonical_model_id": identity.canonical_payload.get("model"),
        "logical_model_id": identity.logical_model_id,
        "source_count": identity.source_count,
        "cached_created_at": cached.created_at,
        "cached_upstream_id": cached.upstream_id,
        "cached_provider_model": cached.provider_model,
        "cached_upstream_url": cached.upstream_url,
        "cached_orig_upstream_elapsed_ms": cached.orig_upstream_elapsed_ms,
        "admission_wait_ms": 0.0,
        "upstream_elapsed_ms": 0.0,
        "usage": usage_from_body(cached.body),
    }


def build_policy_snapshot(config: Any, *, default_timeout_seconds: float) -> dict[str, Any]:
    """Build the policy section of a Gateway /metrics snapshot."""
    return {
        "revision": config.revision,
        "max_upstream_concurrency": config.max_upstream_concurrency,
        "max_inflight_per_key": getattr(config, "max_inflight_per_key", None),
        "credential_max_inflight": {
            credential.id: credential.max_inflight
            for credential in getattr(config, "credentials", ())
        },
        "rpm_limit": config.rpm_limit,
        "request_timeout_seconds": getattr(
            config, "request_timeout_seconds", default_timeout_seconds
        ),
        "tpm_limit": getattr(config, "tpm_limit", None),
        "rate_limit_scope": getattr(config, "rate_limit_scope", "per_token"),
        "cache_mode": getattr(config, "cache_mode", "bypass"),
        "cache_reader_connections": getattr(config, "cache_reader_connections", None),
        "unversioned_canonical_models": unversioned_canonical_models(config),
    }


def build_local_error_audit_row(
    code: str,
    status: int,
    headers: Mapping[str, str],
) -> dict[str, Any]:
    """Construct a proxy_error audit row."""
    return {
        "event": "proxy_error",
        "code": code,
        "status": status,
        "stage": request_stage(headers),
        "correlation_sha256": opaque_sha256(headers.get(CORRELATION_ID_HEADER, "")),
        "cache_profile_sha256": opaque_sha256(headers.get(CACHE_PROFILE_HEADER, "")),
        "cache_status": "bypass",
    }


def build_unexpected_error_audit_row(
    error_type: str,
    headers: Mapping[str, str],
) -> dict[str, Any]:
    """Construct a proxy_unexpected_error audit row."""
    return {
        "event": "proxy_unexpected_error",
        "status": 500,
        "error_type": error_type,
        "stage": request_stage(headers),
        "correlation_sha256": opaque_sha256(headers.get(CORRELATION_ID_HEADER, "")),
        "cache_profile_sha256": opaque_sha256(headers.get(CACHE_PROFILE_HEADER, "")),
        "cache_status": "bypass",
    }


def build_runtime_snapshot(runtime: GatewayRuntime) -> dict[str, Any]:
    """Assemble full authenticated runtime telemetry snapshot."""
    if not runtime.is_ready():
        return {
            "ok": False,
            "provider": runtime.provider,
            "ready": False,
            "error": "runtime config not loaded",
            "config": runtime.watcher.snapshot(),
        }
    config, pool_snapshot, rate_limits, cache_mode = runtime.locked_telemetry_parts()
    cache_snapshot = runtime.cache_metrics.snapshot(
        pending_writes=(
            runtime.response_cache.pending_writes if runtime.response_cache is not None else 0
        ),
        mode=cache_mode,
    )
    runtime_snapshot = runtime.metrics.snapshot()
    runtime_snapshot["cache_hits"] = cache_snapshot["hits"]
    runtime_snapshot["cache"] = cache_snapshot
    return {
        "ok": True,
        "provider": runtime.provider,
        "ready": True,
        **runtime_snapshot,
        "config": runtime.watcher.snapshot(),
        "policy": build_policy_snapshot(
            config, default_timeout_seconds=runtime.default_timeout_seconds
        ),
        "key_pool": pool_snapshot,
        "concurrency": runtime.admission.snapshot(),
        "rate_limit": rate_limits,
        "draining": runtime.admission.snapshot()["draining"],
    }


def record_forward_result(
    runtime: GatewayRuntime,
    audit_ctx: ProxyAuditContext,
    response_headers: Mapping[str, str],
) -> ForwardResult:
    """Record metrics/audit for a completed upstream forward and build ForwardResult."""
    runtime.metrics.status(audit_ctx.status_code)
    runtime.metrics.timing(
        admission_ms=audit_ctx.admission_ms,
        upstream_ms=audit_ctx.upstream_ms,
        usage=TokenUsage(
            prompt_tokens=int(audit_ctx.usage.get("prompt_tokens") or 0),
            completion_tokens=int(audit_ctx.usage.get("completion_tokens") or 0),
        ),
    )
    runtime.audit(build_proxy_audit_row(audit_ctx))
    return ForwardResult(
        status=audit_ctx.status_code,
        headers=filtered_response_headers(dict(response_headers)),
        body=audit_ctx.response_body,
        key_id=audit_ctx.record.opaque_id,
        key_state=audit_ctx.record.state.value,
        admission_wait_ms=audit_ctx.admission_ms,
        upstream_elapsed_ms=audit_ctx.upstream_ms,
        scheduler_reason="least_inflight_round_robin",
        cache_status=audit_ctx.cache_status,
        cache_action=audit_ctx.cache_action,
        cache_key_sha256=audit_ctx.cache_key_sha256,
    )
