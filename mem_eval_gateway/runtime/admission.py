"""Global concurrency admission controller and rolling RPM/TPM rate limiter."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mem_eval_gateway.shared import RequestTooLarge

from .lease import KeyLease, KeyPool
from .models import AdmissionTimeout, GatewayDraining, KeyAcquireRequest, KeyRecord, KeyState


class AdmissionController:
    """Dynamic concurrency gate with graceful drain and idle wait."""

    def __init__(self, limit: int) -> None:
        self._condition = threading.Condition()
        self._limit = max(0, int(limit))
        self._active = 0
        self._queued = 0
        self._draining = False

    def acquire(self, timeout_seconds: float) -> None:
        """Acquire one global upstream concurrency slot or raise timeout/draining."""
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
                        raise AdmissionTimeout("timed out waiting for global concurrency")
                    self._condition.wait(timeout=min(remaining, 0.25))
                self._active += 1
            finally:
                self._queued = max(0, self._queued - 1)

    def release(self) -> None:
        """Release one global upstream concurrency slot."""
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    def set_limit(self, limit: int) -> None:
        """Hot-update the global concurrency cap without disrupting inflight work."""
        with self._condition:
            self._limit = max(0, int(limit))
            self._condition.notify_all()

    def begin_drain(self) -> None:
        """Reject new admissions and wake any waiting callers."""
        with self._condition:
            self._draining = True
            self._condition.notify_all()

    def wait_for_idle(self, timeout_seconds: float) -> bool:
        """Wait until active inflight requests reach zero or timeout expires."""
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        with self._condition:
            while self._active:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
            return True

    def snapshot(self) -> dict[str, int | bool]:
        """Return current admission limit, active, queued, and draining flags."""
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
    """One rolling-window reservation that can be calibrated with actual token usage."""

    def __init__(
        self,
        limiter: RollingRateLimiter,
        entry: _RateEntry,
        estimated_tokens: int,
    ) -> None:
        self.limiter = limiter
        self.entry = entry
        self.estimated_tokens = estimated_tokens
        self._used = False

    def calibrate(self, actual_tokens: int) -> None:
        """Replace the initial token estimate with actual upstream usage once."""
        if self._used:
            return
        self._used = True
        self.limiter.calibrate(self.entry, self.estimated_tokens, actual_tokens)


class RollingRateLimiter:
    """Blocking per-key or shared rolling RPM and optional TPM admission."""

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

    def _reserve_locked(self, estimated: int, now: float) -> RateReservation | None:
        self._purge_locked(now)
        requests_fit = self._used_requests + 1 <= self.request_limit
        tokens_fit = not self.token_limit or self._used_tokens + estimated <= self.token_limit
        if not (requests_fit and tokens_fit):
            return None
        entry = _RateEntry(now, 1, estimated)
        self._entries.append(entry)
        self._used_requests += 1
        self._used_tokens += estimated
        return RateReservation(self, entry, estimated)

    def try_acquire(self, estimated_tokens: int) -> RateReservation | None:
        """Attempt immediate reservation without waiting."""
        estimated = self._estimated_tokens(estimated_tokens)
        with self._condition:
            return self._reserve_locked(estimated, self._now())

    def acquire(self, estimated_tokens: int, timeout_seconds: float) -> RateReservation:
        """Block until rate window capacity is available or raise AdmissionTimeout."""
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
                    raise AdmissionTimeout("timed out waiting for provider rate window")
                waited = True
                delay = min(remaining, 0.05)
                if self._entries:
                    delay = min(
                        delay,
                        max(0.01, self._entries[0].timestamp + self.window_seconds - limiter_now),
                    )
                self._condition.wait(timeout=delay)

    def calibrate(self, entry: _RateEntry, estimated_tokens: int, actual_tokens: int) -> None:
        """Adjust window token usage if the entry is still inside the active window."""
        actual = max(0, int(actual_tokens))
        with self._condition:
            if entry in self._entries:
                self._used_tokens += actual - estimated_tokens
                entry.tokens = actual

    def snapshot(self) -> dict[str, Any]:
        """Return rolling window telemetry."""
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


def acquire_key_with_rate(
    pool: KeyPool,
    config: Any,
    request: KeyAcquireRequest,
    rate_limiter_for: Callable[[KeyRecord], RollingRateLimiter],
) -> tuple[KeyLease, RateReservation]:
    """Jointly acquire an eligible key lease and rolling rate capacity."""
    default_cap = getattr(config, "max_inflight_per_key", None)
    if default_cap is None:
        default_cap = getattr(config, "max_upstream_concurrency", 1)
    if not isinstance(default_cap, int):
        raise ValueError("max_inflight_per_key must be an integer")
    while True:
        excluded: set[str] = set()
        while True:
            try:
                lease = pool.acquire(
                    max_inflight_per_key=default_cap,
                    timeout_seconds=0.0,
                    excluded=excluded,
                    eligible_filter=request.eligible_filter,
                )
            except AdmissionTimeout:
                break
            try:
                reservation = rate_limiter_for(lease.record).try_acquire(request.estimated_tokens)
            except Exception:
                lease.release()
                raise
            if reservation is not None:
                return lease, reservation
            excluded.add(lease.record.spec.id)
            lease.release()
        remaining = request.deadline - time.monotonic()
        if remaining <= 0:
            raise AdmissionTimeout("timed out waiting for a key with concurrency and rate capacity")
        time.sleep(min(0.05, remaining))


def rebuild_rate_limiters(
    pool: KeyPool,
    config: Any,
    existing_limiters: dict[str, RollingRateLimiter],
) -> dict[str, RollingRateLimiter]:
    """Rebuild rolling rate limiters preserving windows whose limits did not change."""
    scope = getattr(config, "rate_limit_scope", "per_token")
    tpm_limit = getattr(config, "tpm_limit", 0)
    targets = (
        ["shared"]
        if scope == "shared"
        else [
            item["id"]
            for item in pool.snapshot()["keys"]
            if item["state"] != KeyState.DRAINING.value
        ]
    )
    result: dict[str, RollingRateLimiter] = {}
    for key in targets:
        existing = existing_limiters.get(key)
        if (
            existing is None
            or existing.request_limit != config.rpm_limit
            or existing.token_limit != tpm_limit
        ):
            existing = RollingRateLimiter(config.rpm_limit, tpm_limit)
        result[key] = existing
    return result
