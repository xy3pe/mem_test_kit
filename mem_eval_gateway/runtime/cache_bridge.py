"""Response cache integration bridge for GatewayRuntime."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from mem_eval_gateway.cache import (
    CacheProfileError,
    CacheRequestIdentity,
    CacheResponseInvalid,
    CacheStoreOptions,
    CacheWriteMetadata,
    ResponseCacheStore,
    cache_profile,
    prepare_cache_request,
    validate_cache_response,
)
from mem_eval_gateway.shared import CACHE_PROFILE_HEADER, GatewayError, parse_cache_action

from .models import ForwardResult, KeyRecord
from .telemetry import build_cache_hit_audit_row

if TYPE_CHECKING:
    from .forwarder import GatewayRuntime


@dataclass(frozen=True)
class CachePlan:
    """Resolved per-request cache identity, mode, store handle, and action."""

    identity: CacheRequestIdentity | None
    mode: str
    store: ResponseCacheStore | None
    action: str

    @property
    def key_sha256(self) -> str:
        """Return hex SHA-256 of canonical cache key, or empty string if bypassed."""
        return self.identity.cache_key.hex() if self.identity is not None else ""

    @property
    def miss_status(self) -> str:
        """Return cache status label when an upstream request executes."""
        return "miss" if self.identity is not None and self.store is not None else "bypass"


def open_response_cache(runtime: GatewayRuntime, config: Any) -> ResponseCacheStore | None:
    """Open ResponseCacheStore according to provider config, or return None in bypass mode."""
    mode = getattr(config, "cache_mode", "bypass")
    if mode == "bypass":
        return None
    writable = mode != "read-only"
    return ResponseCacheStore(
        config.cache_path,
        options=CacheStoreOptions(
            reader_connections=config.cache_reader_connections,
            writer_queue_size=config.cache_writer_queue_size,
            zlib_level=config.cache_zlib_level,
            busy_timeout_ms=config.cache_busy_timeout_ms,
            write_wait_seconds=config.cache_write_wait_seconds,
            read_only=not writable,
            allow_self_heal=writable,
            start_writer=writable,
        ),
        metrics=runtime.cache_metrics,
    )


def prepare_cache_plan(
    runtime: GatewayRuntime,
    body: bytes,
    headers: Mapping[str, str],
) -> CachePlan:
    """Validate cache headers/profile and prepare canonical endpoint-agnostic identity."""
    cache_action = parse_cache_action(headers)
    profile_id = str(headers.get(CACHE_PROFILE_HEADER, "")).strip()
    if not profile_id or cache_action == "bypass":
        runtime.cache_metrics.bypass()
        return CachePlan(None, "bypass", None, cache_action)
    try:
        cache_profile(profile_id)
    except CacheProfileError as exc:
        raise GatewayError(400, "invalid_request", "unknown_cache_profile", str(exc)) from exc
    config, cache_store = runtime.cache_config_snapshot()
    cache_mode = getattr(config, "cache_mode", "bypass")
    if cache_mode == "bypass":
        runtime.cache_metrics.bypass()
        return CachePlan(None, "bypass", None, cache_action)
    if cache_store is None:
        raise GatewayError(
            503,
            "gateway_not_ready",
            "cache_unavailable",
            "configured response cache is not available",
        )
    try:
        identity = prepare_cache_request(
            profile_id,
            body,
            canonical_model_id=runtime.cache_model_identity(body, config),
        )
    except CacheProfileError as exc:
        raise GatewayError(400, "invalid_request", "invalid_cache_request", str(exc)) from exc
    if cache_action == "refresh":
        if cache_mode == "read-only":
            runtime.cache_metrics.bypass()
            return CachePlan(identity, cache_mode, None, cache_action)
        runtime.cache_metrics.refresh()
    return CachePlan(identity, cache_mode, cache_store, cache_action)


def try_cache_hit(
    runtime: GatewayRuntime,
    plan: CachePlan,
    headers: Mapping[str, str],
) -> ForwardResult | None:
    """Serve a cache hit before admission/key selection if action is default and row exists."""
    if plan.identity is None or plan.store is None or plan.action != "default":
        return None
    cached = plan.store.lookup(
        plan.identity.cache_key,
        expected_source_count=plan.identity.source_count,
    )
    if cached is None:
        return None
    runtime.metrics.status(200)
    runtime.audit(
        build_cache_hit_audit_row(
            headers=headers,
            identity=plan.identity,
            cached=cached,
            cache_action=plan.action,
        )
    )
    return ForwardResult(
        status=200,
        headers={"Content-Type": "application/json"},
        body=cached.body,
        key_id="",
        key_state="cache",
        admission_wait_ms=0.0,
        upstream_elapsed_ms=0.0,
        scheduler_reason="cache_hit",
        cache_status="hit",
        cache_action=plan.action,
        cache_key_sha256=plan.key_sha256,
    )


def maybe_write_cache(
    runtime: GatewayRuntime,
    plan: CachePlan,
    record: KeyRecord,
    response: httpx.Response,
    upstream_ms: float,
) -> str | None:
    """Validate and enqueue a cacheable upstream response; return rejection reason if skipped."""
    if (
        plan.identity is None
        or plan.store is None
        or plan.mode not in {"read-write", "read-write-required"}
    ):
        return None
    try:
        validated = validate_cache_response(
            plan.identity,
            status_code=response.status_code,
            body=response.content,
        )
    except CacheResponseInvalid as exc:
        return exc.reason
    metadata = CacheWriteMetadata(
        replace=(plan.action == "refresh"),
        upstream_id=record.upstream.id if record.upstream is not None else "",
        provider_model=record.upstream.model if record.upstream is not None else "",
        upstream_url=runtime.upstream_url_for_record(record),
        orig_upstream_elapsed_ms=round(upstream_ms, 3),
    )
    if not plan.store.enqueue(plan.identity, validated, metadata=metadata):
        return "cache_write_dropped"
    return None
