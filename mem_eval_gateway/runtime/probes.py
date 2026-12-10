"""Background quota recovery probing for GatewayRuntime."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import httpx

from mem_eval_gateway.shared import GatewayError

from .models import KeyRecord, KeyState
from .telemetry import usage_from_body

if TYPE_CHECKING:
    from .forwarder import GatewayRuntime


def _apply_probe_response(
    runtime: GatewayRuntime,
    record: KeyRecord,
    response: httpx.Response,
) -> None:
    if runtime.pool is None or runtime.config is None:
        raise RuntimeError("runtime config not loaded")
    if 200 <= response.status_code < 300:
        runtime.pool.mark_active(record)
        runtime.metrics.probe("successes")
        event = "quota_probe_success"
    elif response.status_code in {401, 403}:
        runtime.mark_auth_failure(record)
        runtime.metrics.probe("failures")
        event = (
            "quota_probe_auth_failure"
            if record.state == KeyState.EXHAUSTED
            else "quota_probe_auth_cooldown"
        )
    else:
        runtime.pool.mark_probe_failed(
            record,
            time.monotonic() + runtime.config.quota_fallback_probe_interval_seconds,
        )
        runtime.metrics.probe("failures")
        event = "quota_probe_failure"
    runtime.state_store.save(runtime.pool)
    runtime.audit(
        {
            "event": event,
            "status": response.status_code,
            "key_id": record.opaque_id,
            "key_state": record.state.value,
        }
    )


def probe_key(runtime: GatewayRuntime, record: KeyRecord) -> None:
    """Execute one quota recovery probe against the key's upstream."""
    if runtime.pool is None or runtime.config is None:
        return
    try:
        runtime.admission.acquire(min(30.0, runtime.default_timeout_seconds))
    except GatewayError:
        runtime.pool.mark_probe_failed(
            record,
            time.monotonic() + runtime.config.quota_fallback_probe_interval_seconds,
        )
        runtime.state_store.save(runtime.pool)
        return
    try:
        limiter = runtime.rate_limiter_for(record)
        reservation = limiter.acquire(1, min(30.0, runtime.default_timeout_seconds))
        runtime.metrics.probe("attempts")
        runtime.metrics.upstream()
        probe_body = runtime.quota_probe_body_for_record(record)
        if probe_body is None:
            return
        response = runtime.client.post(
            runtime.upstream_url_for_record(record),
            headers={
                "Authorization": f"Bearer {record.value}",
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
            },
            content=probe_body,
            timeout=min(30.0, runtime.default_timeout_seconds),
        )
        usage = usage_from_body(response.content)
        reservation.calibrate(int(usage.get("total_tokens") or 1))
        _apply_probe_response(runtime, record, response)
    except Exception as exc:  # noqa: BLE001
        runtime.pool.mark_probe_failed(
            record,
            time.monotonic() + runtime.config.quota_fallback_probe_interval_seconds,
        )
        runtime.state_store.save(runtime.pool)
        runtime.metrics.probe("failures")
        runtime.audit(
            {
                "event": "quota_probe_exception",
                "error_type": type(exc).__name__,
                "key_id": record.opaque_id,
                "key_state": record.state.value,
            }
        )
    finally:
        runtime.admission.release()


def run_quota_probes(runtime: GatewayRuntime) -> None:
    """Poll due quota-exceeded keys until runtime.stop_event is set."""
    while not runtime.stop_event.wait(1.0):
        if not runtime.is_ready() or runtime.quota_probe_payload is None or runtime.pool is None:
            continue
        for record in runtime.pool.due_quota_keys():
            lease = runtime.pool.acquire_quota_probe(record)
            if lease is None:
                continue
            try:
                probe_key(runtime, lease.record)
            finally:
                lease.release()
