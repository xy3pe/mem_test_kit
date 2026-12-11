"""Provider-neutral Gateway runtime orchestrating admission, leasing, cache, and forwarding."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from mem_eval_gateway.cache import CacheMetrics, CacheProfileError, ResponseCacheStore
from mem_eval_gateway.config import (
    HotReloadOptions,
    HotReloadWatcher,
    cache_config_signature,
    unversioned_canonical_models,
)
from mem_eval_gateway.shared import GatewayError, request_timeout_seconds

from .admission import (
    AdmissionController,
    RateReservation,
    RollingRateLimiter,
    acquire_key_with_rate,
    rebuild_rate_limiters,
)
from .cache_bridge import (
    CachePlan,
    maybe_write_cache,
    open_response_cache,
    prepare_cache_plan,
    try_cache_hit,
)
from .lease import KeyLease, KeyPool, KeyStateStore
from .models import (
    AdmissionTimeout,
    ForwardResult,
    GatewayRuntimeSettings,
    KeyAcquireRequest,
    KeyRecord,
    KeySpec,
    RuntimeMetrics,
    key_specs_from_items,
)
from .probes import probe_key as run_single_probe
from .probes import run_quota_probes as run_probe_loop
from .telemetry import (
    AuditLog,
    ProxyAuditContext,
    build_local_error_audit_row,
    build_runtime_snapshot,
    build_unexpected_error_audit_row,
    record_forward_result,
    usage_from_body,
)


@dataclass(frozen=True)
class _ForwardContext:
    body: bytes
    headers: Mapping[str, str]
    started: float
    deadline: float
    plan: CachePlan


@dataclass(frozen=True)
class _UpstreamDispatch:
    headers: Mapping[str, str]
    body: bytes
    timeout: float


@dataclass(frozen=True)
class _UpstreamOutcome:
    response: httpx.Response
    upstream_body: bytes
    admission_ms: float
    upstream_ms: float
    cache_write_rejected: str | None


class GatewayRuntime:
    """Provider-neutral Gateway process state and single-shot upstream forwarding."""

    provider = "unknown"
    business_path = ""
    requires_static_upstream = True

    def __init__(
        self,
        settings: GatewayRuntimeSettings,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        if self.requires_static_upstream and not settings.upstream_url:
            raise ValueError("upstream_url must be non-empty")
        tokens = list(settings.local_tokens)
        if not tokens or len(tokens) != len(set(tokens)):
            raise ValueError("local_tokens must be a non-empty unique list")
        self.upstream_url = settings.upstream_url or ""
        self.local_tokens = frozenset(tokens)
        self.config_path = Path(settings.config_path)
        self._audit_log = AuditLog(settings.audit_jsonl)
        self.audit_path = self._audit_log.path
        self.default_timeout_seconds = float(settings.default_timeout_seconds)
        probe_path = (
            Path(settings.quota_probe_payload_file)
            if settings.quota_probe_payload_file is not None
            else None
        )
        self.quota_probe_payload = (
            probe_path.read_bytes() if probe_path is not None and probe_path.exists() else None
        )
        self.client = client or httpx.Client(
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=20)
        )
        self.stop_event = threading.Event()
        self.metrics = RuntimeMetrics()
        self.admission = AdmissionController(0)
        self.state_store = KeyStateStore(settings.state_file)
        self.pool: KeyPool | None = None
        self.config: Any = None
        self.response_cache: ResponseCacheStore | None = None
        self.cache_metrics = CacheMetrics()
        self._cache_config_signature: tuple[Any, ...] | None = None
        self.rate_limiters: dict[str, RollingRateLimiter] = {}
        self._config_lock = threading.RLock()
        self.watcher = HotReloadWatcher(
            self.config_path,
            settings.loader,
            self.apply_config,
            options=HotReloadOptions(
                stop_event=self.stop_event,
                interval_seconds=settings.watcher_interval_seconds,
            ),
        )
        self.watcher.poll_once()
        self.watcher_thread = threading.Thread(
            target=self.watcher.run,
            name=f"{self.provider}-config-watcher",
            daemon=True,
        )
        self.probe_thread = threading.Thread(
            target=self.run_quota_probes,
            name=f"{self.provider}-quota-probe",
            daemon=True,
        )
        if settings.start_threads:
            self.watcher_thread.start()
            if self.quota_probe_payload is not None:
                self.probe_thread.start()

    def close(self) -> None:
        """Stop background threads, drain admission, flush response cache, and close HTTP client."""
        self.stop_event.set()
        self.admission.begin_drain()
        if self.watcher_thread.is_alive():
            self.watcher_thread.join(timeout=2)
        if self.probe_thread.is_alive():
            self.probe_thread.join(timeout=2)
        if self.response_cache is not None:
            self.response_cache.close()
        self.client.close()

    def is_ready(self) -> bool:
        """Return True once both config and key pool are loaded."""
        with self._config_lock:
            return self.config is not None and self.pool is not None

    def is_authorized(self, token: str) -> bool:
        """Validate a caller's local Gateway Bearer token."""
        return token in self.local_tokens

    def cache_config_snapshot(self) -> tuple[Any, ResponseCacheStore | None]:
        """Return the current config and response cache handle under the config lock."""
        with self._config_lock:
            return self.config, self.response_cache

    def effective_timeout_seconds(self, headers: Mapping[str, str]) -> float:
        """Resolve per-request timeout budget from headers and runtime defaults."""
        return request_timeout_seconds(headers, self.default_timeout_seconds)

    def cache_model_identity(self, body: bytes, config: Any) -> str:
        """Derive endpoint-agnostic logical model identity for response caching."""
        _ = (self, config)
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CacheProfileError("cacheable request body must be JSON") from exc
        if not isinstance(payload, dict):
            raise CacheProfileError("cacheable request body must be a JSON object")
        model = payload.get("model")
        if not isinstance(model, str) or not model.strip():
            raise CacheProfileError("cacheable request model must be a non-empty string")
        return model.strip()

    def key_filter_for_request(
        self,
        body: bytes,
        config: Any,
    ) -> Callable[[KeyRecord], bool] | None:
        """Optional predicate restricting which keys may serve a request."""
        _ = (self, body, config)
        return None

    def upstream_url_for_record(self, record: KeyRecord) -> str:
        """Return the physical upstream URL bound to a selected key record."""
        if record.upstream is not None:
            return record.upstream.url
        if not self.upstream_url:
            raise RuntimeError("credential is missing an upstream URL")
        return self.upstream_url

    def upstream_body_for_record(self, record: KeyRecord, body: bytes) -> bytes:
        """Return the request body forwarded upstream (subclasses may rewrite model alias)."""
        _ = (self, record)
        return body

    def quota_probe_body_for_record(self, record: KeyRecord) -> bytes | None:
        """Return the probe body for one key record."""
        _ = record
        return self.quota_probe_payload

    def upstream_timeout_seconds_for_record(
        self,
        record: KeyRecord,
        remaining_seconds: float,
    ) -> float:
        """Cap upstream timeout by key/upstream budget."""
        _ = (self, record)
        return remaining_seconds

    def transition_transport_error(self, record: KeyRecord, status: int, code: str) -> bool:
        """Optional key state transition hook on upstream transport/timeout errors."""
        _ = (self, record, status, code)
        return False

    def key_specs_for_config(self, config: Any) -> tuple[KeySpec, ...]:
        """Extract KeySpec sequence from a validated provider config."""
        _ = self
        return key_specs_from_items(tuple(config.api_keys))

    def apply_config(self, config: Any) -> None:
        """Apply a newly loaded or hot-reloaded provider configuration atomically."""
        with self._config_lock:
            signature = cache_config_signature(config)
            if (
                self._cache_config_signature is not None
                and signature != self._cache_config_signature
            ):
                raise ValueError("cache configuration is immutable within one Gateway process")
            if self.pool is None:
                self.pool = KeyPool(self.key_specs_for_config(config))
                self.state_store.load(self.pool)
            else:
                self.pool.replace_config(self.key_specs_for_config(config))
            if self.response_cache is None and signature is not None:
                self.response_cache = open_response_cache(self, config)
            self._cache_config_signature = signature
            self.admission.set_limit(config.max_upstream_concurrency)
            self.rate_limiters = rebuild_rate_limiters(self.pool, config, self.rate_limiters)
            self.config = config
            self.state_store.save(self.pool)
        unversioned = unversioned_canonical_models(config)
        if unversioned:
            self.audit(
                {
                    "event": "config_canonical_model_anchor_warning",
                    "revision": getattr(config, "revision", None),
                    "unversioned_canonical_models": unversioned,
                }
            )

    def rate_limiter_for(self, record: KeyRecord) -> RollingRateLimiter:
        """Return the rolling rate limiter governing a key record."""
        with self._config_lock:
            if self.config is None:
                raise GatewayError(
                    503,
                    "gateway_not_ready",
                    "runtime_config_unavailable",
                    "Gateway runtime config is not loaded",
                )
            scope = getattr(self.config, "rate_limit_scope", "per_token")
            key = "shared" if scope == "shared" else record.opaque_id
            limiter = self.rate_limiters.get(key)
            if limiter is None:
                limiter = RollingRateLimiter(
                    self.config.rpm_limit,
                    getattr(self.config, "tpm_limit", 0),
                )
                self.rate_limiters[key] = limiter
            return limiter

    def acquire_key_and_rate(
        self,
        pool: KeyPool,
        config: Any,
        request: KeyAcquireRequest,
    ) -> tuple[KeyLease, RateReservation]:
        """Jointly acquire an eligible key lease and rolling rate capacity."""
        return acquire_key_with_rate(pool, config, request, self.rate_limiter_for)

    def _send_upstream_once(
        self,
        pool: KeyPool,
        record: KeyRecord,
        dispatch: _UpstreamDispatch,
    ) -> httpx.Response:
        try:
            return self.client.post(
                self.upstream_url_for_record(record),
                headers={
                    "Authorization": f"Bearer {record.value}",
                    "Content-Type": dispatch.headers.get("Content-Type", "application/json"),
                    "Accept-Encoding": "identity",
                },
                content=dispatch.body,
                timeout=dispatch.timeout,
            )
        except httpx.TimeoutException as exc:
            if self.transition_transport_error(record, 504, "upstream_timeout"):
                self.state_store.save(pool)
            raise GatewayError(
                504,
                "upstream_timeout",
                "upstream_timeout",
                f"upstream request timed out: {type(exc).__name__}",
            ) from exc
        except httpx.HTTPError as exc:
            if self.transition_transport_error(record, 502, "upstream_transport_error"):
                self.state_store.save(pool)
            raise GatewayError(
                502,
                "upstream_transport_error",
                "upstream_transport_error",
                f"upstream transport failed: {type(exc).__name__}",
            ) from exc

    def _execute_leased_forward(
        self,
        pool: KeyPool,
        lease: KeyLease,
        ctx: _ForwardContext,
    ) -> _UpstreamOutcome:
        upstream_started = time.monotonic()
        admission_ms = (upstream_started - ctx.started) * 1000.0
        remaining = ctx.deadline - upstream_started
        if remaining <= 0:
            raise AdmissionTimeout("request budget expired before upstream call")
        self.metrics.upstream()
        upstream_body = self.upstream_body_for_record(lease.record, ctx.body)
        upstream_timeout = self.upstream_timeout_seconds_for_record(lease.record, remaining)
        response = self._send_upstream_once(
            pool,
            lease.record,
            _UpstreamDispatch(headers=ctx.headers, body=upstream_body, timeout=upstream_timeout),
        )
        upstream_ms = (time.monotonic() - upstream_started) * 1000.0
        body_text = response.content.decode("utf-8", errors="replace")
        if self.transition_response(lease.record, response.status_code, body_text):
            self.state_store.save(pool)
        rejected = maybe_write_cache(self, ctx.plan, lease.record, response, upstream_ms)
        return _UpstreamOutcome(
            response=response,
            upstream_body=upstream_body,
            admission_ms=admission_ms,
            upstream_ms=upstream_ms,
            cache_write_rejected=rejected,
        )

    def forward(
        self,
        body: bytes,
        headers: Mapping[str, str],
        *,
        estimated_tokens: int = 1,
    ) -> ForwardResult:
        """Serve one local business request via cache hit or at most one upstream call."""
        started = time.monotonic()
        self.metrics.request()
        if not self.is_ready():
            raise GatewayError(
                503,
                "gateway_not_ready",
                "runtime_config_unavailable",
                "Gateway runtime config is not loaded",
            )
        timeout_seconds = self.effective_timeout_seconds(headers)
        deadline = started + timeout_seconds
        plan = prepare_cache_plan(self, body, headers)
        cached_result = try_cache_hit(self, plan, headers)
        if cached_result is not None:
            return cached_result

        ctx = _ForwardContext(
            body=body, headers=headers, started=started, deadline=deadline, plan=plan
        )
        self.admission.acquire(timeout_seconds)
        try:
            if deadline - time.monotonic() <= 0:
                raise AdmissionTimeout("request budget expired before key selection")
            with self._config_lock:
                config = self.config
                pool = self.pool
            if pool is None or config is None:
                raise RuntimeError("Gateway runtime config is not loaded")
            lease, reservation = self.acquire_key_and_rate(
                pool,
                config,
                KeyAcquireRequest(
                    estimated_tokens=estimated_tokens,
                    deadline=deadline,
                    eligible_filter=self.key_filter_for_request(body, config),
                ),
            )
            try:
                outcome = self._execute_leased_forward(pool, lease, ctx)
                usage = usage_from_body(outcome.response.content)
                reservation.calibrate(int(usage.get("total_tokens") or estimated_tokens))
                audit_ctx = ProxyAuditContext(
                    headers=ctx.headers,
                    record=lease.record,
                    status_code=outcome.response.status_code,
                    upstream_body=outcome.upstream_body,
                    response_body=outcome.response.content,
                    admission_ms=outcome.admission_ms,
                    upstream_ms=outcome.upstream_ms,
                    cache_status=ctx.plan.miss_status,
                    cache_action=ctx.plan.action,
                    cache_key_sha256=ctx.plan.key_sha256,
                    cache_write_rejected=outcome.cache_write_rejected,
                    usage=usage,
                )
                return record_forward_result(self, audit_ctx, outcome.response.headers)
            finally:
                lease.release()
        except GatewayError as exc:
            self.record_local_error(exc, headers)
            raise
        finally:
            self.admission.release()

    def mark_auth_failure(self, record: KeyRecord) -> bool:
        """Default auth failure handler: exhaust key."""
        if self.pool is None:
            raise RuntimeError("key pool is not initialized")
        return self.pool.mark_exhausted(record)

    def transition_response(self, record: KeyRecord, status: int, body_text: str) -> bool:
        """Provider-specific key lifecycle transition hook after an upstream HTTP response."""
        raise NotImplementedError

    def audit(self, row: Mapping[str, Any]) -> None:
        """Append one non-sensitive JSONL audit event."""
        self._audit_log.write(row)

    def audit_key_transition(self, event: str, record: KeyRecord, status: int) -> None:
        """Record a key lifecycle transition event in the audit log."""
        self.audit(
            {
                "event": event,
                "status": status,
                "key_id": record.opaque_id,
                "key_state": record.state.value,
            }
        )

    def record_local_error(self, error: GatewayError, headers: Mapping[str, str]) -> None:
        """Record a typed local Gateway error once in metrics and audit log."""
        if error.recorded:
            return
        error.recorded = True
        self.metrics.error(error.status)
        self.audit(build_local_error_audit_row(error.code, error.status, headers))

    def record_unexpected_error(self, error: Exception, headers: Mapping[str, str]) -> None:
        """Record an unexpected internal Gateway error."""
        self.metrics.error(500)
        self.audit(build_unexpected_error_audit_row(type(error).__name__, headers))

    def run_quota_probes(self) -> None:
        """Background loop probing due QUOTA_EXCEEDED keys."""
        run_probe_loop(self)

    def _probe_key(self, record: KeyRecord) -> None:
        run_single_probe(self, record)

    def begin_drain(self, timeout_seconds: float = 30.0) -> bool:
        """Stop accepting new requests and wait up to timeout_seconds for inflight work."""
        self.admission.begin_drain()
        return self.admission.wait_for_idle(timeout_seconds)

    def reset_metrics(self) -> None:
        """Reset both runtime and response cache metrics."""
        self.metrics.reset()
        self.cache_metrics.reset()

    def health(self) -> dict[str, Any]:
        """Return lightweight public health status."""
        with self._config_lock:
            revision = getattr(self.config, "revision", None)
        return {
            "ok": True,
            "provider": self.provider,
            "ready": self.is_ready(),
            "revision": revision,
            "draining": self.admission.snapshot()["draining"],
        }

    def locked_telemetry_parts(
        self,
    ) -> tuple[Any, dict[str, Any], dict[str, Any], str]:
        """Return config, key pool snapshot, rate limits, and cache mode under lock."""
        with self._config_lock:
            if self.pool is None or self.config is None:
                raise RuntimeError("Gateway runtime config is not loaded")
            config = self.config
            pool_snapshot = self.pool.snapshot()
            rate_limits = {
                key: limiter.snapshot() for key, limiter in sorted(self.rate_limiters.items())
            }
            cache_mode = getattr(config, "cache_mode", "bypass")
        return config, pool_snapshot, rate_limits, cache_mode

    def snapshot(self) -> dict[str, Any]:
        """Return full authenticated runtime metrics, policy, pool, and cache telemetry."""
        return build_runtime_snapshot(self)
