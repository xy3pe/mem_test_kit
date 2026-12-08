"""Scheduling, key lifecycle, admission, forwarding, and Gateway observability."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx

from .config import (
    HotReloadWatcher,
    LLMUpstream,
    canonical_model_id_has_version_anchor,
)
from .cache_metrics import CacheMetrics
from .cache_profiles import (
    CacheProfileError,
    CacheResponseInvalid,
    cache_profile,
    prepare_cache_request,
    validate_cache_response,
)
from .response_cache import ResponseCacheStore
from .shared import (
    ADMISSION_WAIT_HEADER,
    CACHE_ACTION_HEADER,
    CACHE_KEY_SHA256_HEADER,
    CACHE_PROFILE_HEADER,
    CACHE_STATUS_HEADER,
    CORRELATION_ID_HEADER,
    KEY_ID_HEADER,
    KEY_STATE_HEADER,
    SCHEDULER_REASON_HEADER,
    UPSTREAM_ELAPSED_HEADER,
    GatewayError,
    RequestTooLarge,
    atomic_write_json,
    bearer_token,
    filtered_response_headers,
    opaque_sha256,
    parse_cache_action,
    request_stage,
    request_timeout_seconds,
)


class KeyState(str, Enum):
    ACTIVE = "active"
    COOLING = "cooling"
    QUOTA_EXCEEDED = "quota_exceeded"
    PROBING = "probing"
    EXHAUSTED = "exhausted"
    DRAINING = "draining"


class NoKeyAvailable(GatewayError):
    def __init__(self) -> None:
        super().__init__(
            503,
            "pool_unavailable",
            "pool_unavailable",
            "no active upstream key is available",
        )


class AdmissionTimeout(GatewayError):
    def __init__(self, message: str) -> None:
        super().__init__(
            503,
            "admission_timeout",
            "admission_timeout",
            message,
        )


class GatewayDraining(GatewayError):
    def __init__(self) -> None:
        super().__init__(
            503,
            "gateway_draining",
            "gateway_draining",
            "gateway is draining and does not accept new requests",
        )


@dataclass(frozen=True)
class KeySpec:
    id: str
    value: str
    upstream: LLMUpstream | None = None
    max_inflight: int | None = None


@dataclass
class KeyRecord:
    spec: KeySpec
    generation: int
    state: KeyState = KeyState.ACTIVE
    inflight: int = 0
    cooling_until: float = 0.0
    next_probe_at: float | None = None
    probe_failed: bool = False

    @property
    def value(self) -> str:
        return self.spec.value

    @property
    def upstream(self) -> LLMUpstream | None:
        return self.spec.upstream

    @property
    def key_id(self) -> str:
        return self.spec.id

    @property
    def opaque_id(self) -> str:
        return self.spec.id


@dataclass
class KeyLease:
    pool: "KeyPool"
    record: KeyRecord
    released: bool = False

    def release(self) -> None:
        if not self.released:
            self.pool.release(self.record)
            self.released = True


def _key_specs(
    keys: list[str | KeySpec] | tuple[str | KeySpec, ...],
) -> tuple[KeySpec, ...]:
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
        (item.value, item.upstream.id if item.upstream is not None else None)
        for item in specs
    ]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate key id")
    if len(bindings) != len(set(bindings)):
        raise ValueError("duplicate API key binding")
    return specs


class KeyPool:
    """Thread-safe least-inflight key pool with per-key caps and draining."""

    def __init__(
        self,
        keys: list[str | KeySpec] | tuple[str | KeySpec, ...],
        *,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        specs = _key_specs(keys)
        self._now = now
        self._condition = threading.Condition(threading.RLock())
        self._generation = 0
        self._records: dict[str, KeyRecord] = {}
        self._order: list[str] = []
        self._cursor = 0
        self._removed_total = 0
        for spec in specs:
            self._add_locked(spec)

    def _add_locked(self, spec: KeySpec) -> KeyRecord:
        record = KeyRecord(spec=spec, generation=self._generation)
        self._records[spec.id] = record
        self._order.append(spec.id)
        return record

    def replace_config(
        self, keys: list[str | KeySpec] | tuple[str | KeySpec, ...]
    ) -> None:
        specs = _key_specs(keys)
        with self._condition:
            new_ids = {spec.id for spec in specs}
            current_ids = set(self._records)
            for spec in specs:
                current = self._records.get(spec.id)
                if current is not None and (
                    current.spec.value != spec.value
                    or self._upstream_identity(current.spec.upstream)
                    != self._upstream_identity(spec.upstream)
                ):
                    raise ValueError(
                        f"credential {spec.id!r} changed without a new id"
                    )
            if new_ids != current_ids:
                self._generation += 1
            for value in current_ids - new_ids:
                record = self._records[value]
                if record.inflight:
                    record.state = KeyState.DRAINING
                else:
                    self._remove_locked(value)
            for spec in specs:
                record = self._records.get(spec.id)
                if record is None:
                    self._add_locked(spec)
                elif record.state == KeyState.DRAINING:
                    record.state = KeyState.ACTIVE
                if record is not None:
                    record.spec = spec
            self._order = [spec.id for spec in specs if spec.id in self._records]
            self._cursor = 0
            self._condition.notify_all()

    def _remove_locked(self, value: str) -> None:
        self._records.pop(value, None)
        if value in self._order:
            self._order.remove(value)
        self._removed_total += 1

    @staticmethod
    def _upstream_identity(upstream: LLMUpstream | None):
        if upstream is None:
            return None
        return (
            upstream.id,
            upstream.url,
            upstream.model,
            upstream.canonical_model_id,
        )

    def _recover_expired_locked(self) -> None:
        now = self._now()
        for record in self._records.values():
            if record.state == KeyState.COOLING and now >= record.cooling_until:
                record.state = KeyState.ACTIVE
                record.cooling_until = 0.0

    def _choose_locked(
        self,
        max_inflight_per_key: int,
        excluded: set[str] | None = None,
        eligible_filter: Callable[[KeyRecord], bool] | None = None,
    ) -> KeyRecord | None:
        self._recover_expired_locked()
        excluded_values = excluded or set()
        def group_inflight(value: str) -> int:
            return sum(
                item.inflight
                for item in self._records.values()
                if item.spec.value == value
            )

        eligible = {
            value
            for value in self._order
            if (
                value not in excluded_values
                and self._records[value].state == KeyState.ACTIVE
                and group_inflight(self._records[value].spec.value)
                < (
                    self._records[value].spec.max_inflight
                    or max_inflight_per_key
                )
                and (
                    eligible_filter is None
                    or eligible_filter(self._records[value])
                )
            )
        }
        if not eligible:
            return None
        minimum = min(
            group_inflight(self._records[value].spec.value)
            for value in eligible
        )
        tied = [
            value
            for value in self._order
            if value in eligible
            and group_inflight(self._records[value].spec.value) == minimum
        ]
        if not tied:
            return None
        start = self._cursor % len(self._order)
        ordered_tied = [
            value
            for offset in range(len(self._order))
            if (value := self._order[(start + offset) % len(self._order)]) in tied
        ]
        chosen = ordered_tied[0]
        self._cursor = (self._order.index(chosen) + 1) % len(self._order)
        return self._records[chosen]

    def acquire(
        self,
        *,
        max_inflight_per_key: int,
        timeout_seconds: float,
        excluded: set[str] | None = None,
        eligible_filter: Callable[[KeyRecord], bool] | None = None,
    ) -> KeyLease:
        deadline = self._now() + max(0.0, timeout_seconds)
        with self._condition:
            while True:
                record = self._choose_locked(
                    max_inflight_per_key, excluded, eligible_filter
                )
                if record is not None:
                    record.inflight += 1
                    return KeyLease(self, record)
                now = self._now()
                active = [
                    item
                    for item in self._records.values()
                    if (
                        item.state == KeyState.ACTIVE
                        and (
                            eligible_filter is None or eligible_filter(item)
                        )
                    )
                ]
                cooling_until = [
                    item.cooling_until
                    for item in self._records.values()
                    if (
                        item.state == KeyState.COOLING
                        and (
                            eligible_filter is None or eligible_filter(item)
                        )
                    )
                ]
                if not active and not cooling_until:
                    raise NoKeyAvailable()
                remaining = deadline - now
                if remaining <= 0:
                    raise AdmissionTimeout(
                        "timed out waiting for an upstream key slot"
                    )
                wait_seconds = min(remaining, 0.25)
                if cooling_until:
                    wait_seconds = min(
                        wait_seconds,
                        max(0.01, min(cooling_until) - now),
                    )
                self._condition.wait(timeout=wait_seconds)

    def acquire_quota_probe(self, record: KeyRecord) -> KeyLease | None:
        with self._condition:
            if record.state != KeyState.QUOTA_EXCEEDED:
                return None
            record.state = KeyState.PROBING
            record.inflight += 1
            return KeyLease(self, record)

    def release(self, record: KeyRecord) -> None:
        with self._condition:
            record.inflight = max(0, record.inflight - 1)
            if record.state == KeyState.DRAINING and record.inflight == 0:
                self._remove_locked(record.spec.id)
            self._condition.notify_all()

    def mark_rate_limited(self, record: KeyRecord, cooldown_seconds: float) -> bool:
        with self._condition:
            if record.state not in {
                KeyState.ACTIVE,
                KeyState.COOLING,
                KeyState.PROBING,
            }:
                return False
            transitioned = record.state != KeyState.COOLING
            record.state = KeyState.COOLING
            record.cooling_until = self._now() + max(0.0, cooldown_seconds)
            record.next_probe_at = None
            record.probe_failed = False
            self._condition.notify_all()
            return transitioned

    def mark_quota_exceeded(self, record: KeyRecord, next_probe_at: float) -> bool:
        with self._condition:
            if record.state not in {KeyState.ACTIVE, KeyState.COOLING}:
                return False
            record.state = KeyState.QUOTA_EXCEEDED
            record.cooling_until = 0.0
            record.next_probe_at = next_probe_at
            record.probe_failed = False
            self._condition.notify_all()
            return True

    def mark_probe_failed(self, record: KeyRecord, next_probe_at: float) -> None:
        with self._condition:
            record.state = KeyState.QUOTA_EXCEEDED
            record.next_probe_at = next_probe_at
            record.probe_failed = True
            self._condition.notify_all()

    def mark_active(self, record: KeyRecord) -> None:
        with self._condition:
            record.state = KeyState.ACTIVE
            record.cooling_until = 0.0
            record.next_probe_at = None
            record.probe_failed = False
            self._condition.notify_all()

    def mark_exhausted(self, record: KeyRecord) -> bool:
        with self._condition:
            if record.state in {KeyState.EXHAUSTED, KeyState.DRAINING}:
                return False
            record.state = KeyState.EXHAUSTED
            record.next_probe_at = None
            self._condition.notify_all()
            return True

    def recover_states(self, states: set[KeyState]) -> int:
        with self._condition:
            recovered = 0
            for record in self._records.values():
                if record.state not in states:
                    continue
                record.state = KeyState.ACTIVE
                record.cooling_until = 0.0
                record.next_probe_at = None
                record.probe_failed = False
                recovered += 1
            if recovered:
                self._condition.notify_all()
            return recovered

    def due_quota_keys(self) -> list[KeyRecord]:
        with self._condition:
            now = self._now()
            return [
                record
                for record in self._records.values()
                if (
                    record.state == KeyState.QUOTA_EXCEEDED
                    and record.next_probe_at is not None
                    and now >= record.next_probe_at
                )
            ]

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            self._recover_expired_locked()
            counts = {state.value: 0 for state in KeyState}
            keys = []
            for record in self._records.values():
                counts[record.state.value] += 1
                keys.append(
                    {
                        "id": record.opaque_id,
                        "state": record.state.value,
                        "inflight": record.inflight,
                        "cooling_until": record.cooling_until or None,
                        "next_probe_at": record.next_probe_at,
                        "probe_failed": record.probe_failed,
                    }
                )
            return {
                "total": len(self._records),
                **counts,
                "removed_total": self._removed_total,
                "keys": keys,
            }

    def export_state(self) -> dict[str, Any]:
        with self._condition:
            now_monotonic = self._now()
            now_wall = time.time()
            keys = []
            for record in self._records.values():
                keys.append(
                    {
                        "key_id": record.key_id,
                        "generation": record.generation,
                        "state": record.state.value,
                        "cooling_until_wall": (
                            now_wall + (record.cooling_until - now_monotonic)
                            if record.cooling_until
                            else None
                        ),
                        "next_probe_at_wall": (
                            now_wall + (record.next_probe_at - now_monotonic)
                            if record.next_probe_at is not None
                            else None
                        ),
                        "probe_failed": record.probe_failed,
                    }
                )
            return {"schema_version": 1, "keys": keys}

    def restore_state(self, payload: Mapping[str, Any]) -> None:
        items = payload.get("keys")
        if not isinstance(items, list):
            raise ValueError("key state keys must be a list")
        with self._condition:
            now_monotonic = self._now()
            now_wall = time.time()
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                record = next(
                    (
                        current
                        for current in self._records.values()
                        if current.key_id == item.get("key_id")
                        and current.generation == item.get("generation")
                    ),
                    None,
                )
                if record is None:
                    continue
                try:
                    state = KeyState(item.get("state", KeyState.ACTIVE.value))
                except ValueError:
                    continue
                if state == KeyState.PROBING:
                    state = KeyState.QUOTA_EXCEEDED
                record.state = state
                cooling_wall = item.get("cooling_until_wall")
                if isinstance(cooling_wall, (int, float)):
                    record.cooling_until = now_monotonic + max(
                        0.0, float(cooling_wall) - now_wall
                    )
                probe_wall = item.get("next_probe_at_wall")
                if isinstance(probe_wall, (int, float)):
                    record.next_probe_at = now_monotonic + max(
                        0.0, float(probe_wall) - now_wall
                    )
                record.probe_failed = bool(item.get("probe_failed", False))


class KeyStateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def save(self, pool: KeyPool) -> None:
        with self._lock:
            atomic_write_json(self.path, pool.export_state())

    def load(self, pool: KeyPool) -> None:
        if not self.path.exists():
            return
        with self._lock:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            pool.restore_state(payload)


class AdmissionController:
    def __init__(self, limit: int) -> None:
        self._condition = threading.Condition()
        self._limit = max(0, int(limit))
        self._active = 0
        self._queued = 0
        self._draining = False

    def acquire(self, timeout_seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        with self._condition:
            if self._draining:
                raise GatewayDraining()
            self._queued += 1
            try:
                while self._draining or self._active >= self._limit:
                    if self._draining:
                        raise GatewayDraining()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AdmissionTimeout(
                            "timed out waiting for global concurrency"
                        )
                    self._condition.wait(timeout=min(remaining, 0.25))
                self._active += 1
            finally:
                self._queued = max(0, self._queued - 1)

    def release(self) -> None:
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    def set_limit(self, limit: int) -> None:
        with self._condition:
            self._limit = max(0, int(limit))
            self._condition.notify_all()

    def begin_drain(self) -> None:
        with self._condition:
            self._draining = True
            self._condition.notify_all()

    def wait_for_idle(self, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        with self._condition:
            while self._active:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
            return True

    def snapshot(self) -> dict[str, int | bool]:
        with self._condition:
            return {
                "limit": self._limit,
                "active": self._active,
                "queued": self._queued,
                "draining": self._draining,
            }


@dataclass
class _RateEntry:
    timestamp: float
    requests: int
    tokens: int


class RateReservation:
    def __init__(
        self, limiter: "RollingRateLimiter", entry: _RateEntry, estimated_tokens: int
    ) -> None:
        self.limiter = limiter
        self.entry = entry
        self.estimated_tokens = estimated_tokens
        self._used = False

    def calibrate(self, actual_tokens: int) -> None:
        if self._used:
            return
        self._used = True
        self.limiter.calibrate(self.entry, self.estimated_tokens, actual_tokens)


class RollingRateLimiter:
    """Blocking per-key rolling RPM and optional TPM admission."""

    def __init__(
        self,
        request_limit: int,
        token_limit: int = 0,
        *,
        window_seconds: float = 60.0,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        if request_limit <= 0:
            raise ValueError("request_limit must be positive")
        if token_limit < 0:
            raise ValueError("token_limit must be non-negative")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.request_limit = request_limit
        self.token_limit = token_limit
        self.window_seconds = float(window_seconds)
        self._now = now
        self._condition = threading.Condition()
        self._entries: list[_RateEntry] = []
        self._used_requests = 0
        self._used_tokens = 0
        self._wait_count = 0
        self._wait_seconds = 0.0
        self._timeout_count = 0

    def _purge_locked(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._entries and self._entries[0].timestamp <= cutoff:
            entry = self._entries.pop(0)
            self._used_requests -= entry.requests
            self._used_tokens -= entry.tokens

    def _estimated_tokens(self, estimated_tokens: int) -> int:
        estimated = max(1, int(estimated_tokens))
        if self.token_limit and estimated > self.token_limit:
            raise RequestTooLarge(
                f"estimated tokens {estimated} exceed TPM limit {self.token_limit}"
            )
        return estimated

    def _reserve_locked(
        self, estimated: int, now: float
    ) -> RateReservation | None:
        self._purge_locked(now)
        requests_fit = self._used_requests + 1 <= self.request_limit
        tokens_fit = (
            not self.token_limit
            or self._used_tokens + estimated <= self.token_limit
        )
        if not (requests_fit and tokens_fit):
            return None
        entry = _RateEntry(now, 1, estimated)
        self._entries.append(entry)
        self._used_requests += 1
        self._used_tokens += estimated
        return RateReservation(self, entry, estimated)

    def try_acquire(self, estimated_tokens: int) -> RateReservation | None:
        estimated = self._estimated_tokens(estimated_tokens)
        with self._condition:
            return self._reserve_locked(estimated, self._now())

    def acquire(
        self, estimated_tokens: int, timeout_seconds: float
    ) -> RateReservation:
        estimated = self._estimated_tokens(estimated_tokens)
        started = time.monotonic()
        deadline = started + max(0.0, timeout_seconds)
        waited = False
        with self._condition:
            while True:
                limiter_now = self._now()
                reservation = self._reserve_locked(estimated, limiter_now)
                if reservation is not None:
                    if waited:
                        self._wait_count += 1
                        self._wait_seconds += time.monotonic() - started
                    return reservation
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._timeout_count += 1
                    raise AdmissionTimeout(
                        "timed out waiting for provider rate window"
                    )
                waited = True
                delay = min(remaining, 0.05)
                if self._entries:
                    delay = min(
                        delay,
                        max(
                            0.01,
                            self._entries[0].timestamp
                            + self.window_seconds
                            - limiter_now,
                        ),
                    )
                self._condition.wait(timeout=delay)

    def calibrate(
        self, entry: _RateEntry, estimated_tokens: int, actual_tokens: int
    ) -> None:
        actual = max(0, int(actual_tokens))
        with self._condition:
            if entry in self._entries:
                self._used_tokens += actual - estimated_tokens
                entry.tokens = actual

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            self._purge_locked(self._now())
            return {
                "request_limit": self.request_limit,
                "token_limit": self.token_limit or None,
                "window_seconds": self.window_seconds,
                "used_requests": self._used_requests,
                "used_tokens": self._used_tokens,
                "wait_count": self._wait_count,
                "wait_seconds": self._wait_seconds,
                "timeout_count": self._timeout_count,
            }


class RuntimeMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.requests = 0
        self.upstream_requests = 0
        self.errors = 0
        self.statuses: dict[str, int] = {}
        self.rotations = {
            "rate_limit": 0,
            "quota": 0,
            "auth": 0,
        }
        self.probes = {
            "attempts": 0,
            "successes": 0,
            "failures": 0,
        }
        self.admission_wait_ms = 0.0
        self.upstream_elapsed_ms = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def request(self) -> None:
        with self._lock:
            self.requests += 1

    def upstream(self) -> None:
        with self._lock:
            self.upstream_requests += 1

    def status(self, status: int) -> None:
        with self._lock:
            self.statuses[str(status)] = self.statuses.get(str(status), 0) + 1

    def error(self, status: int) -> None:
        with self._lock:
            self.errors += 1
            self.statuses[str(status)] = self.statuses.get(str(status), 0) + 1

    def rotation(self, kind: str) -> None:
        with self._lock:
            self.rotations[kind] = self.rotations.get(kind, 0) + 1

    def probe(self, kind: str) -> None:
        with self._lock:
            self.probes[kind] = self.probes.get(kind, 0) + 1

    def timing(
        self,
        *,
        admission_ms: float,
        upstream_ms: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        with self._lock:
            self.admission_wait_ms += max(0.0, admission_ms)
            self.upstream_elapsed_ms += max(0.0, upstream_ms)
            self.prompt_tokens += max(0, prompt_tokens)
            self.completion_tokens += max(0, completion_tokens)

    def reset(self) -> None:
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


@dataclass(frozen=True)
class ForwardResult:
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


def next_quota_reset_monotonic(
    reset_time: str,
    timezone_name: str,
    *,
    now_monotonic: float | None = None,
) -> float:
    hour, minute = (int(value) for value in reset_time.split(":", 1))
    timezone = ZoneInfo(timezone_name)
    now = datetime.now(timezone)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    monotonic_now = time.monotonic() if now_monotonic is None else now_monotonic
    return monotonic_now + max(0.0, candidate.timestamp() - time.time())


class GatewayRuntime:
    """Provider-neutral Gateway process state and one-shot forwarding."""

    provider = "unknown"
    business_path = ""
    requires_static_upstream = True

    def __init__(
        self,
        *,
        upstream_url: str | None = None,
        local_tokens: list[str],
        config_path: str | Path,
        state_file: str | Path,
        audit_jsonl: str | Path,
        loader: Callable[[str | Path], Any],
        default_timeout_seconds: float,
        quota_probe_payload_file: str | Path | None = None,
        client: httpx.Client | None = None,
        start_threads: bool = True,
        watcher_interval_seconds: float = 5.0,
    ) -> None:
        if self.requires_static_upstream and not upstream_url:
            raise ValueError("upstream_url must be non-empty")
        if not local_tokens or len(local_tokens) != len(set(local_tokens)):
            raise ValueError("local_tokens must be a non-empty unique list")
        self.upstream_url = upstream_url or ""
        self.local_tokens = frozenset(local_tokens)
        self.config_path = Path(config_path)
        self.audit_path = Path(audit_jsonl)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_timeout_seconds = float(default_timeout_seconds)
        self.quota_probe_payload = (
            Path(quota_probe_payload_file).read_bytes()
            if quota_probe_payload_file is not None
            and Path(quota_probe_payload_file).exists()
            else None
        )
        self.client = client or httpx.Client(
            limits=httpx.Limits(
                max_connections=None,
                max_keepalive_connections=20,
            )
        )
        self.stop_event = threading.Event()
        self.metrics = RuntimeMetrics()
        self.admission = AdmissionController(0)
        self.state_store = KeyStateStore(state_file)
        self.pool: KeyPool | None = None
        self.config: Any = None
        self.response_cache: ResponseCacheStore | None = None
        self.cache_metrics = CacheMetrics()
        self._cache_config_signature: tuple[Any, ...] | None = None
        self.rate_limiters: dict[str, RollingRateLimiter] = {}
        self._config_lock = threading.RLock()
        self._audit_lock = threading.Lock()
        self.watcher = HotReloadWatcher(
            self.config_path,
            loader,
            self.apply_config,
            self.stop_event,
            interval_seconds=watcher_interval_seconds,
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
        if start_threads:
            self.watcher_thread.start()
            if self.quota_probe_payload is not None:
                self.probe_thread.start()

    def close(self) -> None:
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
        with self._config_lock:
            return self.config is not None and self.pool is not None

    def is_authorized(self, token: str) -> bool:
        return token in self.local_tokens

    def effective_timeout_seconds(self, headers: Mapping[str, str]) -> float:
        return request_timeout_seconds(headers, self.default_timeout_seconds)

    def cache_model_identity(self, body: bytes, config: Any) -> str:
        return self.upstream_url

    def key_filter_for_request(
        self, body: bytes, config: Any
    ) -> Callable[[KeyRecord], bool] | None:
        return None

    def upstream_url_for_record(self, record: KeyRecord) -> str:
        if record.upstream is not None:
            return record.upstream.url
        if not self.upstream_url:
            raise RuntimeError("credential is missing an upstream URL")
        return self.upstream_url

    def upstream_body_for_record(self, record: KeyRecord, body: bytes) -> bytes:
        return body

    def quota_probe_body_for_record(self, record: KeyRecord) -> bytes | None:
        return self.quota_probe_payload

    def upstream_timeout_seconds_for_record(
        self, record: KeyRecord, remaining_seconds: float
) -> float:
        return remaining_seconds

    def transition_transport_error(
        self, record: KeyRecord, status: int, code: str
) -> bool:
        return False

    def key_specs_for_config(self, config: Any) -> tuple[KeySpec, ...]:
        return _key_specs(tuple(config.api_keys))

    def apply_config(self, config: Any) -> None:
        with self._config_lock:
            cache_signature = self._cache_signature(config)
            if (
                self._cache_config_signature is not None
                and cache_signature != self._cache_config_signature
            ):
                raise ValueError("cache configuration is immutable within one Gateway process")
            if self.pool is None:
                self.pool = KeyPool(self.key_specs_for_config(config))
                self.state_store.load(self.pool)
            else:
                self.pool.replace_config(self.key_specs_for_config(config))
            if self.response_cache is None and cache_signature is not None:
                mode = getattr(config, "cache_mode", "bypass")
                if mode != "bypass":
                    writable = mode != "read-only"
                    self.response_cache = ResponseCacheStore(
                        config.cache_path,
                        reader_connections=config.cache_reader_connections,
                        writer_queue_size=config.cache_writer_queue_size,
                        zlib_level=config.cache_zlib_level,
                        busy_timeout_ms=config.cache_busy_timeout_ms,
                        write_wait_seconds=config.cache_write_wait_seconds,
                        read_only=not writable,
                        allow_self_heal=writable,
                        start_writer=writable,
                        metrics=self.cache_metrics,
                    )
            self._cache_config_signature = cache_signature
            self.admission.set_limit(config.max_upstream_concurrency)
            self.rate_limiters = self._build_rate_limiters(config)
            self.config = config
            self.state_store.save(self.pool)
        unversioned = sorted(
            {
                upstream.canonical_model_id
                for upstream in getattr(config, "upstreams", ())
                if not canonical_model_id_has_version_anchor(
                    upstream.canonical_model_id
                )
            }
        )
        if unversioned:
            self.audit(
                {
                    "event": "config_canonical_model_anchor_warning",
                    "revision": getattr(config, "revision", None),
                    "unversioned_canonical_models": unversioned,
                }
            )

    def _cache_signature(self, config: Any) -> tuple[Any, ...] | None:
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

    def _build_rate_limiters(self, config: Any) -> dict[str, RollingRateLimiter]:
        assert self.pool is not None
        scope = getattr(config, "rate_limit_scope", "per_token")
        tpm_limit = getattr(config, "tpm_limit", 0)
        if scope == "shared":
            existing = self.rate_limiters.get("shared")
            if (
                existing is None
                or existing.request_limit != config.rpm_limit
                or existing.token_limit != tpm_limit
            ):
                existing = RollingRateLimiter(config.rpm_limit, tpm_limit)
            return {"shared": existing}
        result: dict[str, RollingRateLimiter] = {}
        for opaque_id in self._active_key_ids():
            existing = self.rate_limiters.get(opaque_id)
            if (
                existing is None
                or existing.request_limit != config.rpm_limit
                or existing.token_limit != tpm_limit
            ):
                existing = RollingRateLimiter(config.rpm_limit, tpm_limit)
            result[opaque_id] = existing
        return result

    def _active_key_ids(self) -> list[str]:
        assert self.pool is not None
        return [
            item["id"]
            for item in self.pool.snapshot()["keys"]
            if item["state"] != KeyState.DRAINING.value
        ]

    def rate_limiter_for(self, record: KeyRecord) -> RollingRateLimiter:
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
        *,
        pool: KeyPool,
        config: Any,
        estimated_tokens: int,
        deadline: float,
        eligible_filter: Callable[[KeyRecord], bool] | None = None,
    ) -> tuple[KeyLease, RateReservation]:
        default_max_inflight = getattr(
            config,
            "max_inflight_per_key",
            None,
        )
        if default_max_inflight is None:
            default_max_inflight = getattr(
                config, "max_upstream_concurrency", 1
            )
        while True:
            excluded: set[str] = set()
            while True:
                try:
                    lease = pool.acquire(
                        max_inflight_per_key=default_max_inflight,
                        timeout_seconds=0.0,
                        excluded=excluded,
                        eligible_filter=eligible_filter,
                    )
                except AdmissionTimeout:
                    break
                try:
                    reservation = self.rate_limiter_for(
                        lease.record
                    ).try_acquire(estimated_tokens)
                except Exception:
                    lease.release()
                    raise
                if reservation is not None:
                    return lease, reservation
                excluded.add(lease.record.spec.id)
                lease.release()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdmissionTimeout(
                    "timed out waiting for a key with concurrency and rate capacity"
                )
            time.sleep(min(0.05, remaining))

    def forward(
        self,
        body: bytes,
        headers: Mapping[str, str],
        *,
        estimated_tokens: int = 1,
    ) -> ForwardResult:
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
        cache_identity, cache_mode, cache_store, cache_action = (
            self._prepare_cache(body, headers)
        )
        cache_key_sha256 = (
            cache_identity.cache_key.hex()
            if cache_identity is not None
            else ""
        )
        cache_status = (
            "miss"
            if cache_identity is not None and cache_store is not None
            else "bypass"
        )
        if (
            cache_identity is not None
            and cache_store is not None
            and cache_action == "default"
        ):
            cached = cache_store.lookup(
                cache_identity.cache_key,
                expected_source_count=cache_identity.source_count,
            )
            if cached is not None:
                cached_body = cached.body
                usage = self._usage_from_body(cached_body)
                self.metrics.status(200)
                self.audit(
                    {
                        "event": "proxy_cache_hit",
                        "status": 200,
                        "stage": request_stage(headers),
                        "correlation_sha256": opaque_sha256(
                            headers.get(CORRELATION_ID_HEADER, "")
                        ),
                        "cache_profile_sha256": opaque_sha256(
                            headers.get(CACHE_PROFILE_HEADER, "")
                        ),
                        "cache_key_sha256": cache_key_sha256,
                        "cache_status": "hit",
                        "cache_action": cache_action,
                        "canonical_model_id": cache_identity.canonical_payload.get(
                            "model"
                        ),
                        "source_count": cache_identity.source_count,
                        "cached_created_at": cached.created_at,
                        "cached_upstream_id": cached.upstream_id,
                        "cached_provider_model": cached.provider_model,
                        "cached_orig_upstream_elapsed_ms": cached.orig_upstream_elapsed_ms,
                        "admission_wait_ms": 0.0,
                        "upstream_elapsed_ms": 0.0,
                        "usage": usage,
                    }
                )
                return ForwardResult(
                    status=200,
                    headers={"Content-Type": "application/json"},
                    body=cached_body,
                    key_id="",
                    key_state="cache",
                    admission_wait_ms=0.0,
                    upstream_elapsed_ms=0.0,
                    scheduler_reason="cache_hit",
                    cache_status="hit",
                    cache_action=cache_action,
                    cache_key_sha256=cache_key_sha256,
                )
        self.admission.acquire(timeout_seconds)
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdmissionTimeout("request budget expired before key selection")
            with self._config_lock:
                config = self.config
                assert self.pool is not None
                pool = self.pool
            eligible_filter = self.key_filter_for_request(body, config)
            lease, reservation = self.acquire_key_and_rate(
                pool=pool,
                config=config,
                estimated_tokens=estimated_tokens,
                deadline=deadline,
                eligible_filter=eligible_filter,
            )
            try:
                upstream_started = time.monotonic()
                admission_ms = (upstream_started - started) * 1000.0
                remaining = deadline - upstream_started
                if remaining <= 0:
                    lease.release()
                    raise AdmissionTimeout("request budget expired before upstream call")
                self.metrics.upstream()
                upstream_body = self.upstream_body_for_record(
                    lease.record, body
                )
                upstream_timeout = self.upstream_timeout_seconds_for_record(
                    lease.record, remaining
                )
                try:
                    response = self.client.post(
                        self.upstream_url_for_record(lease.record),
                        headers={
                            "Authorization": f"Bearer {lease.record.value}",
                            "Content-Type": headers.get(
                                "Content-Type", "application/json"
                            ),
                            "Accept-Encoding": "identity",
                        },
                        content=upstream_body,
                        timeout=upstream_timeout,
                    )
                except httpx.TimeoutException as exc:
                    if self.transition_transport_error(
                        lease.record, 504, "upstream_timeout"
                    ):
                        self.state_store.save(pool)
                    raise GatewayError(
                        504,
                        "upstream_timeout",
                        "upstream_timeout",
                        f"upstream request timed out: {type(exc).__name__}",
                    ) from exc
                except httpx.HTTPError as exc:
                    if self.transition_transport_error(
                        lease.record, 502, "upstream_transport_error"
                    ):
                        self.state_store.save(pool)
                    raise GatewayError(
                        502,
                        "upstream_transport_error",
                        "upstream_transport_error",
                        f"upstream transport failed: {type(exc).__name__}",
                    ) from exc
                upstream_ms = (time.monotonic() - upstream_started) * 1000.0
                body_text = response.content.decode("utf-8", errors="replace")
                transitioned = self.transition_response(
                    lease.record, response.status_code, body_text
                )
                if transitioned:
                    self.state_store.save(pool)
                cache_write_rejected: str | None = None
                upstream_id_value = (
                    lease.record.upstream.id
                    if lease.record.upstream is not None
                    else ""
                )
                provider_model_value = (
                    lease.record.upstream.model
                    if lease.record.upstream is not None
                    else ""
                )
                if (
                    cache_identity is not None
                    and cache_store is not None
                    and cache_mode in {"read-write", "read-write-required"}
                ):
                    try:
                        validated_response = validate_cache_response(
                            cache_identity,
                            status_code=response.status_code,
                            body=response.content,
                        )
                    except CacheResponseInvalid as exc:
                        cache_write_rejected = exc.reason
                    else:
                        if not cache_store.enqueue(
                            cache_identity,
                            validated_response,
                            replace=(cache_action == "refresh"),
                            upstream_id=upstream_id_value,
                            provider_model=provider_model_value,
                            orig_upstream_elapsed_ms=round(upstream_ms, 3),
                        ):
                            cache_write_rejected = "cache_write_dropped"
                usage = self._usage_from_body(response.content)
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
                if reservation is not None:
                    reservation.calibrate(
                        int(usage.get("total_tokens") or estimated_tokens)
                    )
                self.metrics.status(response.status_code)
                self.metrics.timing(
                    admission_ms=admission_ms,
                    upstream_ms=upstream_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                )
                audit_row = {
                    "event": "proxy_request",
                    "status": response.status_code,
                    "stage": request_stage(headers),
                    "correlation_sha256": opaque_sha256(
                        headers.get(CORRELATION_ID_HEADER, "")
                    ),
                    "cache_profile_sha256": opaque_sha256(
                        headers.get(CACHE_PROFILE_HEADER, "")
                    ),
                    "key_id": lease.record.opaque_id,
                    "key_state": lease.record.state.value,
                    "upstream_id": (
                        lease.record.upstream.id
                        if lease.record.upstream is not None
                        else None
                    ),
                    "provider_model": (
                        lease.record.upstream.model
                        if lease.record.upstream is not None
                        else None
                    ),
                    "canonical_model_id": (
                        lease.record.upstream.canonical_model_id
                        if lease.record.upstream is not None
                        else None
                    ),
                    "admission_wait_ms": admission_ms,
                    "upstream_elapsed_ms": upstream_ms,
                    "scheduler_reason": "least_inflight_round_robin",
                    "cache_status": cache_status,
                    "cache_action": cache_action,
                    **(
                        {"cache_key_sha256": cache_key_sha256}
                        if cache_key_sha256
                        else {}
                    ),
                    "usage": usage,
                }
                if cache_write_rejected is not None:
                    audit_row["cache_write_rejected"] = cache_write_rejected
                if not 200 <= response.status_code < 300:
                    audit_row["upstream_request_body"] = upstream_body.decode(
                        "utf-8", errors="replace"
                    )
                    audit_row["upstream_error_body"] = body_text
                self.audit(audit_row)
                return ForwardResult(
                    status=response.status_code,
                    headers=filtered_response_headers(dict(response.headers)),
                    body=response.content,
                    key_id=lease.record.opaque_id,
                    key_state=lease.record.state.value,
                    admission_wait_ms=admission_ms,
                    upstream_elapsed_ms=upstream_ms,
                    scheduler_reason="least_inflight_round_robin",
                    cache_status=cache_status,
                    cache_action=cache_action,
                    cache_key_sha256=cache_key_sha256,
                )
            finally:
                lease.release()
        except GatewayError as exc:
            self.record_local_error(exc, headers)
            raise
        finally:
            self.admission.release()

    def _prepare_cache(
        self,
        body: bytes,
        headers: Mapping[str, str],
    ) -> tuple[Any | None, str, ResponseCacheStore | None, str]:
        cache_action = parse_cache_action(headers)
        profile_id = str(headers.get(CACHE_PROFILE_HEADER, "")).strip()
        if not profile_id or cache_action == "bypass":
            self.cache_metrics.bypass()
            return None, "bypass", None, cache_action
        try:
            cache_profile(profile_id)
        except CacheProfileError as exc:
            raise GatewayError(
                400,
                "invalid_request",
                "unknown_cache_profile",
                str(exc),
            ) from exc
        with self._config_lock:
            config = self.config
            cache_store = self.response_cache
        cache_mode = getattr(config, "cache_mode", "bypass")
        if cache_mode == "bypass":
            self.cache_metrics.bypass()
            return None, "bypass", None, cache_action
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
                canonical_model_id=self.cache_model_identity(body, config),
            )
        except CacheProfileError as exc:
            raise GatewayError(
                400,
                "invalid_request",
                "invalid_cache_request",
                str(exc),
            ) from exc
        if cache_action == "refresh":
            if cache_mode == "read-only":
                self.cache_metrics.bypass()
                return identity, cache_mode, None, cache_action
            self.cache_metrics.refresh()
        return identity, cache_mode, cache_store, cache_action

    def mark_auth_failure(self, record: KeyRecord) -> bool:
        assert self.pool is not None
        return self.pool.mark_exhausted(record)

    def transition_response(
        self, record: KeyRecord, status: int, body_text: str
    ) -> bool:
        raise NotImplementedError

    def _usage_from_body(self, body: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        usage = payload.get("usage") if isinstance(payload, dict) else None
        return dict(usage) if isinstance(usage, Mapping) else {}

    def audit(self, row: Mapping[str, Any]) -> None:
        payload = {"timestamp": time.time(), **dict(row)}
        with self._audit_lock:
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def audit_key_transition(
        self,
        event: str,
        record: KeyRecord,
        status: int,
    ) -> None:
        self.audit(
            {
                "event": event,
                "status": status,
                "key_id": record.opaque_id,
                "key_state": record.state.value,
            }
        )

    def record_local_error(self, error: GatewayError, headers: Mapping[str, str]) -> None:
        if getattr(error, "_mem2_recorded", False):
            return
        setattr(error, "_mem2_recorded", True)
        self.metrics.error(error.status)
        self.audit(
            {
                "event": "proxy_error",
                "code": error.code,
                "status": error.status,
                "stage": request_stage(headers),
                "correlation_sha256": opaque_sha256(
                    headers.get(CORRELATION_ID_HEADER, "")
                ),
                "cache_profile_sha256": opaque_sha256(
                    headers.get(CACHE_PROFILE_HEADER, "")
                ),
                "cache_status": "bypass",
            }
        )

    def record_unexpected_error(
        self, error: Exception, headers: Mapping[str, str]
    ) -> None:
        status = 500
        self.metrics.error(status)
        self.audit(
            {
                "event": "proxy_unexpected_error",
                "status": status,
                "error_type": type(error).__name__,
                "stage": request_stage(headers),
                "correlation_sha256": opaque_sha256(
                    headers.get(CORRELATION_ID_HEADER, "")
                ),
                "cache_profile_sha256": opaque_sha256(
                    headers.get(CACHE_PROFILE_HEADER, "")
                ),
                "cache_status": "bypass",
            }
        )

    def run_quota_probes(self) -> None:
        while not self.stop_event.wait(1.0):
            if not self.is_ready() or self.quota_probe_payload is None:
                continue
            for record in self.pool.due_quota_keys():
                lease = self.pool.acquire_quota_probe(record)
                if lease is None:
                    continue
                try:
                    self._probe_key(lease.record)
                finally:
                    lease.release()

    def _probe_key(self, record: KeyRecord) -> None:
        try:
            self.admission.acquire(min(30.0, self.default_timeout_seconds))
        except GatewayError:
            self.pool.mark_probe_failed(
                record,
                time.monotonic()
                + self.config.quota_fallback_probe_interval_seconds,
            )
            self.state_store.save(self.pool)
            return
        try:
            if self.config is None or self.pool is None:
                raise RuntimeError("runtime config not loaded")
            limiter = self.rate_limiter_for(record)
            reservation = limiter.acquire(
                1,
                min(30.0, self.default_timeout_seconds),
            )
            self.metrics.probe("attempts")
            self.metrics.upstream()
            probe_body = self.quota_probe_body_for_record(record)
            if probe_body is None:
                return
            response = self.client.post(
                self.upstream_url_for_record(record),
                headers={
                    "Authorization": f"Bearer {record.value}",
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                },
                content=probe_body,
                timeout=min(30.0, self.default_timeout_seconds),
            )
            usage = self._usage_from_body(response.content)
            reservation.calibrate(int(usage.get("total_tokens") or 1))
            if 200 <= response.status_code < 300:
                self.pool.mark_active(record)
                self.metrics.probe("successes")
                event = "quota_probe_success"
            elif response.status_code in {401, 403}:
                self.mark_auth_failure(record)
                self.metrics.probe("failures")
                event = (
                    "quota_probe_auth_failure"
                    if record.state == KeyState.EXHAUSTED
                    else "quota_probe_auth_cooldown"
                )
            else:
                self.pool.mark_probe_failed(
                    record,
                    time.monotonic()
                    + self.config.quota_fallback_probe_interval_seconds,
                )
                self.metrics.probe("failures")
                event = "quota_probe_failure"
            self.state_store.save(self.pool)
            self.audit(
                {
                    "event": event,
                    "status": response.status_code,
                    "key_id": record.opaque_id,
                    "key_state": record.state.value,
                }
            )
        except Exception as exc:
            self.pool.mark_probe_failed(
                record,
                time.monotonic()
                + self.config.quota_fallback_probe_interval_seconds,
            )
            self.state_store.save(self.pool)
            self.metrics.probe("failures")
            self.audit(
                {
                    "event": "quota_probe_exception",
                    "error_type": type(exc).__name__,
                    "key_id": record.opaque_id,
                    "key_state": record.state.value,
                }
            )
        finally:
            self.admission.release()

    def begin_drain(self, timeout_seconds: float = 30.0) -> bool:
        self.admission.begin_drain()
        return self.admission.wait_for_idle(timeout_seconds)

    def reset_metrics(self) -> None:
        self.metrics.reset()
        self.cache_metrics.reset()

    def health(self) -> dict[str, Any]:
        with self._config_lock:
            revision = getattr(self.config, "revision", None)
        return {
            "ok": True,
            "provider": self.provider,
            "ready": self.is_ready(),
            "revision": revision,
            "draining": self.admission.snapshot()["draining"],
        }

    def snapshot(self) -> dict[str, Any]:
        if not self.is_ready():
            return {
                "ok": False,
                "provider": self.provider,
                "ready": False,
                "error": "runtime config not loaded",
                "config": self.watcher.snapshot(),
            }
        with self._config_lock:
            config = self.config
            pool_snapshot = self.pool.snapshot()
            rate_limits = {
                key: limiter.snapshot()
                for key, limiter in sorted(self.rate_limiters.items())
            }
            cache_mode = getattr(config, "cache_mode", "bypass")
        cache_snapshot = self.cache_metrics.snapshot(
            pending_writes=(
                self.response_cache.pending_writes
                if self.response_cache is not None
                else 0
            ),
            mode=cache_mode,
        )
        runtime_snapshot = self.metrics.snapshot()
        runtime_snapshot["cache_hits"] = cache_snapshot["hits"]
        runtime_snapshot["cache"] = cache_snapshot
        return {
            "ok": True,
            "provider": self.provider,
            "ready": True,
            **runtime_snapshot,
            "config": self.watcher.snapshot(),
            "policy": {
                "revision": config.revision,
                "max_upstream_concurrency": config.max_upstream_concurrency,
                "max_inflight_per_key": getattr(
                    config, "max_inflight_per_key", None
                ),
                "credential_max_inflight": {
                    credential.id: credential.max_inflight
                    for credential in getattr(config, "credentials", ())
                },
                "rpm_limit": config.rpm_limit,
                "request_timeout_seconds": getattr(
                    config, "request_timeout_seconds", self.default_timeout_seconds
                ),
                "tpm_limit": getattr(config, "tpm_limit", None),
                "rate_limit_scope": getattr(config, "rate_limit_scope", "per_token"),
                "cache_mode": cache_mode,
                "cache_reader_connections": getattr(
                    config, "cache_reader_connections", None
                ),
                "unversioned_canonical_models": sorted(
                    {
                        upstream.canonical_model_id
                        for upstream in getattr(config, "upstreams", ())
                        if not canonical_model_id_has_version_anchor(
                            upstream.canonical_model_id
                        )
                    }
                ),
            },
            "key_pool": pool_snapshot,
            "concurrency": self.admission.snapshot(),
            "rate_limit": rate_limits,
            "draining": self.admission.snapshot()["draining"],
        }


def read_business_body(
    handler: Any, *, max_bytes: int = 64 * 1024 * 1024
) -> bytes:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError as exc:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_content_length",
            "Content-Length must be an integer",
        ) from exc
    if length <= 0:
        raise GatewayError(
            400,
            "invalid_request",
            "empty_request_body",
            "request body must not be empty",
        )
    if length > max_bytes:
        raise RequestTooLarge(
            f"request body exceeds local Gateway limit of {max_bytes} bytes"
        )
    return handler.rfile.read(length)


def authorize_runtime(
    runtime: GatewayRuntime, headers: Mapping[str, str]
) -> str:
    token = bearer_token(headers)
    if not runtime.is_authorized(token):
        raise GatewayError(
            401,
            "unauthorized",
            "invalid_local_token",
            "invalid local Gateway token",
        )
    return token


class GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256
    runtime: GatewayRuntime


class GatewayRequestHandler(BaseHTTPRequestHandler):
    """Provider-neutral HTTP listener over one GatewayRuntime."""

    protocol_version = "HTTP/1.1"
    server_version = "Mem2Gateway/1.0"

    @property
    def runtime(self) -> GatewayRuntime:
        return self.server.runtime  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        try:
            if path == "/health":
                health = self.runtime.health()
                self._send_json(
                    200 if health["ready"] else 503,
                    health,
                    scheduler_reason="health",
                )
                return
            if path == "/metrics":
                authorize_runtime(self.runtime, self.headers)
                self._send_json(200, self.runtime.snapshot(), scheduler_reason="metrics")
                return
            raise GatewayError(404, "not_found", "not_found", "route not found")
        except GatewayError as exc:
            self.runtime.record_local_error(exc, self.headers)
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.runtime.record_unexpected_error(exc, self.headers)
            self._send_error(
                GatewayError(
                    500,
                    "gateway_internal_error",
                    "unexpected_gateway_error",
                    "unexpected Gateway error",
                )
            )

    def do_POST(self) -> None:
        split = urlsplit(self.path)
        try:
            authorize_runtime(self.runtime, self.headers)
            if split.path == "/metrics/reset":
                self.runtime.reset_metrics()
                self._send_json(200, {"ok": True}, scheduler_reason="metrics_reset")
                return
            if split.path == "/admin/drain":
                query = parse_qs(split.query)
                raw_timeout = (query.get("timeout_seconds") or ["30"])[0]
                try:
                    timeout_seconds = float(raw_timeout)
                except ValueError as exc:
                    raise GatewayError(
                        400,
                        "invalid_request",
                        "invalid_drain_timeout",
                        "timeout_seconds must be a positive number",
                    ) from exc
                if timeout_seconds <= 0:
                    raise GatewayError(
                        400,
                        "invalid_request",
                        "invalid_drain_timeout",
                        "timeout_seconds must be a positive number",
                    )
                drained = self.runtime.begin_drain(timeout_seconds)
                self._send_json(
                    200,
                    {
                        "ok": drained,
                        "provider": self.runtime.provider,
                        "draining": True,
                        "inflight": self.runtime.admission.snapshot()["active"],
                    },
                    scheduler_reason="drain",
                )
                return
            if split.path == self.business_path:
                body = read_business_body(self)
                estimated_tokens = self.estimate_tokens(body)
                result = self.runtime.forward(
                    body,
                    self.headers,
                    estimated_tokens=estimated_tokens,
                )
                self._send_upstream(result)
                return
            raise GatewayError(404, "not_found", "not_found", "route not found")
        except GatewayError as exc:
            self.runtime.record_local_error(exc, self.headers)
            self._send_error(exc)

        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.runtime.record_unexpected_error(exc, self.headers)
            self._send_error(
                GatewayError(
                    500,
                    "gateway_internal_error",
                    "unexpected_gateway_error",
                    "unexpected Gateway error",
                )
            )

    @property
    def business_path(self) -> str:
        return self.runtime.business_path

    def estimate_tokens(self, body: bytes) -> int:
        return 1

    def _send_upstream(self, result: ForwardResult) -> None:
        self.send_response(result.status)
        for name, value in result.headers.items():
            if name.lower() in {"content-length", "content-encoding"}:
                continue
            self.send_header(name, value)
        self.send_header(CACHE_STATUS_HEADER, result.cache_status)
        self.send_header(CACHE_ACTION_HEADER, result.cache_action)
        if result.cache_key_sha256:
            self.send_header(CACHE_KEY_SHA256_HEADER, result.cache_key_sha256)
        self.send_header(KEY_ID_HEADER, result.key_id)
        self.send_header(KEY_STATE_HEADER, result.key_state)
        self.send_header(ADMISSION_WAIT_HEADER, f"{result.admission_wait_ms:.3f}")
        self.send_header(UPSTREAM_ELAPSED_HEADER, f"{result.upstream_elapsed_ms:.3f}")
        self.send_header(SCHEDULER_REASON_HEADER, result.scheduler_reason)
        self.send_header("Content-Length", str(len(result.body)))
        self.end_headers()
        self.wfile.write(result.body)

    def _send_error(self, error: GatewayError) -> None:
        self._send_json(
            error.status,
            error.payload(),
            scheduler_reason="gateway_local_error",
        )

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        scheduler_reason: str,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header(CACHE_STATUS_HEADER, "bypass")
        self.send_header(SCHEDULER_REASON_HEADER, scheduler_reason)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
