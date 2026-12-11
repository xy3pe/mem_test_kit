"""Runtime data models, error types, metrics, and timing utilities."""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mem_eval_gateway.config.schema import LLMUpstream
from mem_eval_gateway.shared import GatewayError


class KeyState(str, Enum):
    """Lifecycle state of an upstream API key record."""

    ACTIVE = "active"
    COOLING = "cooling"
    QUOTA_EXCEEDED = "quota_exceeded"
    PROBING = "probing"
    EXHAUSTED = "exhausted"
    DRAINING = "draining"


class NoKeyAvailable(GatewayError):
    """Raised when no eligible active or cooling upstream key exists."""

    def __init__(self) -> None:
        super().__init__(
            503,
            "pool_unavailable",
            "pool_unavailable",
            "no active upstream key is available",
        )


class AdmissionTimeout(GatewayError):
    """Raised when a request times out waiting for concurrency, key, or rate capacity."""

    def __init__(self, message: str) -> None:
        super().__init__(
            503,
            "admission_timeout",
            "admission_timeout",
            message,
        )


class GatewayDraining(GatewayError):
    """Raised when new requests arrive while the Gateway is draining."""

    def __init__(self) -> None:
        super().__init__(
            503,
            "gateway_draining",
            "gateway_draining",
            "gateway is draining and does not accept new requests",
        )


@dataclass(frozen=True)
class KeySpec:
    """Immutable upstream credential specification."""

    id: str
    value: str
    upstream: LLMUpstream | None = None
    max_inflight: int | None = None


@dataclass
class KeyRecord:
    """Mutable live scheduling state for one upstream credential."""

    spec: KeySpec
    generation: int
    state: KeyState = KeyState.ACTIVE
    inflight: int = 0
    cooling_until: float = 0.0
    next_probe_at: float | None = None
    probe_failed: bool = False

    @property
    def value(self) -> str:
        """Return the raw upstream API key secret."""
        return self.spec.value

    @property
    def upstream(self) -> LLMUpstream | None:
        """Return the bound LLM upstream descriptor, if any."""
        return self.spec.upstream

    @property
    def key_id(self) -> str:
        """Return the opaque credential identifier."""
        return self.spec.id

    @property
    def opaque_id(self) -> str:
        """Return the opaque credential identifier for headers and audit logs."""
        return self.spec.id


@dataclass(frozen=True)
class TokenUsage:
    """Prompt and completion token counts for metrics recording."""

    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass(frozen=True)
class ForwardResult:
    """Completed local Gateway response produced by cache hit or one upstream request."""

    status: int
    headers: Mapping[str, str]
    body: bytes
    key_id: str
    key_state: str
    admission_wait_ms: float
    upstream_elapsed_ms: float
    scheduler_reason: str
    cache_status: str
    cache_action: str = "default"
    cache_key_sha256: str = ""


@dataclass(frozen=True)
class GatewayRuntimeSettings:
    """Initialization settings for GatewayRuntime."""

    local_tokens: Sequence[str]
    config_path: str | Path
    state_file: str | Path
    audit_jsonl: str | Path
    loader: Callable[[str | Path], Any]
    default_timeout_seconds: float
    upstream_url: str | None = None
    quota_probe_payload_file: str | Path | None = None
    start_threads: bool = True
    watcher_interval_seconds: float = 5.0


@dataclass(frozen=True)
class KeyAcquireRequest:
    """Parameters for acquiring a key lease together with a rate reservation."""

    estimated_tokens: int
    deadline: float
    eligible_filter: Callable[[KeyRecord], bool] | None = None


def key_specs_from_items(keys: Sequence[str | KeySpec]) -> tuple[KeySpec, ...]:
    """Validate and normalize raw key strings or KeySpec entries."""
    if not keys:
        raise ValueError("key pool must not be empty")
    specs = tuple(
        item
        if isinstance(item, KeySpec)
        else KeySpec(
            id=hashlib.sha256(item.encode("utf-8")).hexdigest(),
            value=item,
        )
        for item in keys
    )
    ids = [item.id for item in specs]
    bindings = [
        (item.value, item.upstream.id if item.upstream is not None else None) for item in specs
    ]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate key id")
    if len(bindings) != len(set(bindings)):
        raise ValueError("duplicate API key binding")
    return specs


def next_quota_reset_monotonic(
    reset_time: str,
    timezone_name: str,
    *,
    now_monotonic: float | None = None,
) -> float:
    """Compute the monotonic timestamp of the next wall-clock quota reset."""
    hour, minute = (int(value) for value in reset_time.split(":", 1))
    timezone = ZoneInfo(timezone_name)
    now = datetime.now(timezone)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    monotonic_now = time.monotonic() if now_monotonic is None else now_monotonic
    return monotonic_now + max(0.0, candidate.timestamp() - time.time())


class RuntimeMetrics:
    """Thread-safe runtime counters for one Gateway process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.requests = 0
        self.upstream_requests = 0
        self.errors = 0
        self.statuses: dict[str, int] = {}
        self.rotations = {"rate_limit": 0, "quota": 0, "auth": 0}
        self.probes = {"attempts": 0, "successes": 0, "failures": 0}
        self.admission_wait_ms = 0.0
        self.upstream_elapsed_ms = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def request(self) -> None:
        """Increment total local requests."""
        with self._lock:
            self.requests += 1

    def upstream(self) -> None:
        """Increment upstream forwarding attempts."""
        with self._lock:
            self.upstream_requests += 1

    def status(self, status_code: int) -> None:
        """Record an HTTP response status code."""
        with self._lock:
            key = str(status_code)
            self.statuses[key] = self.statuses.get(key, 0) + 1

    def error(self, status_code: int) -> None:
        """Record a local Gateway error and its HTTP status code."""
        with self._lock:
            self.errors += 1
            key = str(status_code)
            self.statuses[key] = self.statuses.get(key, 0) + 1

    def rotation(self, kind: str) -> None:
        """Record a key rotation transition by category."""
        with self._lock:
            self.rotations[kind] = self.rotations.get(kind, 0) + 1

    def probe(self, kind: str) -> None:
        """Record a quota probe attempt, success, or failure."""
        with self._lock:
            self.probes[kind] = self.probes.get(kind, 0) + 1

    def timing(
        self,
        *,
        admission_ms: float,
        upstream_ms: float,
        usage: TokenUsage | None = None,
    ) -> None:
        """Accumulate admission/upstream latencies and token counts."""
        tokens = usage or TokenUsage()
        with self._lock:
            self.admission_wait_ms += max(0.0, admission_ms)
            self.upstream_elapsed_ms += max(0.0, upstream_ms)
            self.prompt_tokens += max(0, tokens.prompt_tokens)
            self.completion_tokens += max(0, tokens.completion_tokens)

    def reset(self) -> None:
        """Reset all counters and update started_at."""
        with self._lock:
            self.started_at = time.time()
            self.requests = 0
            self.upstream_requests = 0
            self.errors = 0
            self.statuses = {}
            self.rotations = {"rate_limit": 0, "quota": 0, "auth": 0}
            self.probes = {"attempts": 0, "successes": 0, "failures": 0}
            self.admission_wait_ms = 0.0
            self.upstream_elapsed_ms = 0.0
            self.prompt_tokens = 0
            self.completion_tokens = 0

    def snapshot(self) -> dict[str, Any]:
        """Return a consistent dictionary snapshot of runtime counters."""
        with self._lock:
            return {
                "started_at": self.started_at,
                "requests": self.requests,
                "upstream_requests": self.upstream_requests,
                "cache_hits": 0,
                "errors": self.errors,
                "statuses": dict(self.statuses),
                "rotation": dict(self.rotations),
                "probe": dict(self.probes),
                "timings": {
                    "admission_wait_ms": self.admission_wait_ms,
                    "upstream_elapsed_ms": self.upstream_elapsed_ms,
                },
                "usage": {
                    "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                },
            }
