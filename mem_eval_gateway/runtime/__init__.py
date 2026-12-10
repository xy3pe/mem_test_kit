"""Gateway runtime primitives: models, admission, key pool, forwarder, and HTTP server."""

from __future__ import annotations

from mem_eval_gateway.shared import GatewayError, RequestTooLarge

from .admission import AdmissionController, RateReservation, RollingRateLimiter
from .forwarder import GatewayRuntime
from .lease import KeyLease, KeyPool, KeyStateStore
from .models import (
    AdmissionTimeout,
    ForwardResult,
    GatewayDraining,
    GatewayRuntimeSettings,
    KeyAcquireRequest,
    KeyRecord,
    KeySpec,
    KeyState,
    NoKeyAvailable,
    RuntimeMetrics,
    TokenUsage,
    key_specs_from_items,
    next_quota_reset_monotonic,
)
from .server import (
    GatewayHTTPServer,
    GatewayRequestHandler,
    authorize_runtime,
    read_business_body,
)

__all__ = [
    "AdmissionController",
    "AdmissionTimeout",
    "ForwardResult",
    "GatewayDraining",
    "GatewayError",
    "GatewayHTTPServer",
    "GatewayRequestHandler",
    "GatewayRuntime",
    "GatewayRuntimeSettings",
    "KeyAcquireRequest",
    "KeyLease",
    "KeyPool",
    "KeyRecord",
    "KeySpec",
    "KeyState",
    "KeyStateStore",
    "NoKeyAvailable",
    "RateReservation",
    "RequestTooLarge",
    "RollingRateLimiter",
    "RuntimeMetrics",
    "TokenUsage",
    "authorize_runtime",
    "key_specs_from_items",
    "next_quota_reset_monotonic",
    "read_business_body",
]
