#!/usr/bin/env python3
"""Shared runtime for hot-reloadable proxy key pools and admission control."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo


class KeyState(str, Enum):
    ACTIVE = "active"
    COOLING = "cooling"
    QUOTA_EXCEEDED = "quota_exceeded"
    PROBING = "probing"
    EXHAUSTED = "exhausted"
    PERMISSION_DENIED = "permission_denied"
    DRAINING = "draining"
    REMOVED = "removed"


@dataclass
class KeyRecord:
    value: str
    generation: int
    state: KeyState = KeyState.ACTIVE
    inflight: int = 0
    state_until: float = 0.0
    quota_exceeded_at: float | None = None
    next_probe_at: float | None = None
    probe_failed: bool = False
    opaque_id: str = ""

    @property
    def key_id(self) -> str:
        return hashlib.sha256(self.value.encode()).hexdigest()


@dataclass
class KeyLease:
    pool: "KeyPool"
    record: KeyRecord

    def release(self) -> None:
        self.pool.release(self.record)


class KeyPool:
    """Thread-safe round-robin key pool with explicit leases and draining."""

    def __init__(self, keys: list[str], now: Callable[[], float] = time.monotonic) -> None:
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate API key")
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._now = now
        self._generation = 0
        self._records: dict[str, KeyRecord] = {}
        self._order: list[str] = []
        self._cursor = 0
        self._removed_total = 0
        for value in keys:
            self._add(value)

    def _add(self, value: str) -> KeyRecord:
        record = KeyRecord(
            value=value,
            generation=self._generation,
            opaque_id=hashlib.sha256(
                f"{self._generation}:{value}".encode()
            ).hexdigest()[:16],
        )
        self._records[value] = record
        self._order.append(value)
        return record

    def replace_config(self, keys: list[str]) -> None:
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate API key")
        with self._lock:
            current_values = set(self._records)
            if current_values != set(keys):
                self._generation += 1
            current = set(self._records)
            for value in current - set(keys):
                record = self._records[value]
                if record.inflight == 0:
                    self._remove_locked(value)
                else:
                    record.state = KeyState.DRAINING
            for value in keys:
                if value in self._records:
                    record = self._records[value]
                    if record.state == KeyState.REMOVED:
                        self._add(value)
                    elif record.state == KeyState.DRAINING and value in keys:
                        record.state = KeyState.ACTIVE
                else:
                    self._add(value)
            self._order = [
                value for value in self._order if value in self._records
            ] + [value for value in keys if value not in self._order]

    def _remove_locked(self, value: str) -> None:
        self._records.pop(value, None)
        if value in self._order:
            self._order.remove(value)
        self._removed_total += 1

    def _recover_expired(self, record: KeyRecord) -> None:
        if record.state == KeyState.COOLING and self._now() >= record.state_until:
            record.state = KeyState.ACTIVE

    def acquire(self, *, wait_for_cooling: bool = False) -> KeyLease:
        with self._condition:
            while True:
                for _ in range(len(self._order)):
                    self._cursor = (self._cursor + 1) % len(self._order)
                    value = self._order[self._cursor]
                    record = self._records[value]
                    self._recover_expired(record)
                    if record.state != KeyState.ACTIVE:
                        continue
                    record.inflight += 1
                    return KeyLease(self, record)
                if not wait_for_cooling:
                    raise RuntimeError("no active API key")
                cooling_until = [
                    record.state_until
                    for record in self._records.values()
                    if record.state == KeyState.COOLING
                ]
                if not cooling_until:
                    raise RuntimeError("no active API key")
                delay = max(0.01, min(cooling_until) - self._now())
                self._condition.wait(timeout=min(delay, 1.0))

    def release(self, record: KeyRecord) -> None:
        with self._lock:
            record.inflight = max(0, record.inflight - 1)
            if record.state == KeyState.DRAINING and record.inflight == 0:
                self._remove_locked(record.value)
            self._condition.notify_all()

    def mark_rate_limited(self, record: KeyRecord, cooldown: float) -> None:
        with self._lock:
            if record.state in {KeyState.ACTIVE, KeyState.COOLING}:
                record.state = KeyState.COOLING
                record.state_until = self._now() + max(0.0, cooldown)
                self._condition.notify_all()

    def mark_quota_exceeded(
        self, record: KeyRecord, next_probe_at: float
    ) -> None:
        with self._lock:
            if record.state == KeyState.QUOTA_EXCEEDED:
                return
            record.state = KeyState.QUOTA_EXCEEDED
            record.quota_exceeded_at = self._now()
            record.next_probe_at = next_probe_at
            record.probe_failed = False
            self._condition.notify_all()

    def mark_probing(self, record: KeyRecord) -> None:
        with self._lock:
            record.state = KeyState.PROBING

    def mark_probe_failed(self, record: KeyRecord, next_probe_at: float) -> None:
        with self._lock:
            record.state = KeyState.QUOTA_EXCEEDED
            record.next_probe_at = next_probe_at
            record.probe_failed = True
            self._condition.notify_all()

    def mark_active(self, record: KeyRecord) -> None:
        with self._lock:
            record.state = KeyState.ACTIVE
            record.state_until = 0.0
            record.quota_exceeded_at = None
            record.next_probe_at = None
            record.probe_failed = False
            self._condition.notify_all()

    def mark_exhausted(self, record: KeyRecord) -> None:
        with self._lock:
            record.state = KeyState.EXHAUSTED

    def mark_permission_denied(self, record: KeyRecord) -> None:
        with self._lock:
            record.state = KeyState.PERMISSION_DENIED

    def due_quota_keys(self) -> list[KeyRecord]:
        with self._lock:
            now = self._now()
            return [
                record
                for record in self._records.values()
                if record.state == KeyState.QUOTA_EXCEEDED
                and record.next_probe_at is not None
                and now >= record.next_probe_at
            ]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counts = {state.value: 0 for state in KeyState}
            for record in self._records.values():
                self._recover_expired(record)
                counts[record.state.value] += 1
            return {
                "total": len(self._records),
                **{key: value for key, value in counts.items() if key != "removed"},
                "removed_total": self._removed_total,
                "keys": [
                    {
                        "id": record.opaque_id,
                        "state": record.state.value,
                        "inflight": record.inflight,
                        "state_until": record.state_until,
                        "next_probe_at": record.next_probe_at,
                    }
                    for record in self._records.values()
                ],
            }


class DynamicConcurrencyLimiter:
    def __init__(self, initial_limit: int) -> None:
        self._condition = threading.Condition()
        self._limit = max(0, int(initial_limit))
        self._active = 0
        self._queued = 0
        self._paused = False

    def acquire(self) -> None:
        with self._condition:
            self._queued += 1
            try:
                while self._paused or self._active >= self._limit:
                    self._condition.wait(timeout=1.0)
                self._active += 1
            finally:
                self._queued = max(0, self._queued - 1)

    def release(self) -> None:
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify()

    def set_limit(self, limit: int) -> None:
        with self._condition:
            self._limit = max(0, int(limit))
            self._condition.notify_all()

    def set_paused(self, paused: bool) -> None:
        with self._condition:
            self._paused = bool(paused)
            self._condition.notify_all()

    def snapshot(self) -> dict[str, int | bool]:
        with self._condition:
            return {
                "limit": self._limit,
                "active": self._active,
                "queued": self._queued,
                "paused": self._paused,
            }


class RollingRateLimiter:
    """Conservative local rolling-window admission for RPM and TPM."""

    def __init__(
        self,
        request_limit: int,
        token_limit: int,
        window_seconds: float = 60.0,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.request_limit = max(1, int(request_limit))
        self.token_limit = max(1, int(token_limit))
        self.window_seconds = float(window_seconds)
        self._now = now
        self._condition = threading.Condition()
        self._entries: list[tuple[float, int, int]] = []
        self._used_requests = 0
        self._used_tokens = 0

    def _purge(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._entries and self._entries[0][0] <= cutoff:
            _timestamp, requests, tokens = self._entries.pop(0)
            self._used_requests -= requests
            self._used_tokens -= tokens

    def acquire(self, estimated_tokens: int) -> None:
        estimated = max(1, int(estimated_tokens))
        if estimated > self.token_limit:
            raise ValueError("request exceeds token window limit")
        with self._condition:
            while True:
                now = self._now()
                self._purge(now)
                if self._used_requests + 1 <= self.request_limit and (
                    self._used_tokens + estimated <= self.token_limit
                ):
                    self._entries.append((now, 1, estimated))
                    self._used_requests += 1
                    self._used_tokens += estimated
                    return
                self._condition.wait(timeout=0.05)

    def calibrate(self, actual_tokens: int, estimated_tokens: int) -> None:
        with self._condition:
            if self._entries:
                timestamp, requests, _estimated = self._entries[-1]
                self._entries[-1] = (timestamp, requests, max(1, int(actual_tokens)))
            self._used_tokens += max(0, int(actual_tokens)) - max(
                0, int(estimated_tokens)
            )

    def snapshot(self) -> dict[str, int]:
        with self._condition:
            self._purge(self._now())
            return {
                "request_limit": self.request_limit,
                "token_limit": self.token_limit,
                "used_requests": self._used_requests,
                "used_tokens": self._used_tokens,
            }


@dataclass
class ProviderRuntimeConfig:
    api_keys: list[str]
    max_upstream_concurrency: int
    rate_limit_cooldown_seconds: float
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    rate_limit_scope: str = "shared"
    quota_reset_time: str = "00:00"
    quota_reset_timezone: str = "Asia/Shanghai"
    quota_fallback_probe_interval_seconds: float = 3600.0


@dataclass
class RuntimeConfig:
    schema_version: int
    revision: int
    llm: ProviderRuntimeConfig
    embedding: ProviderRuntimeConfig
    raw: dict[str, Any] = field(default_factory=dict)


class ConfigError(ValueError):
    pass


def _require_int(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{name} must be an integer >= {minimum}")
    return value


def _parse_provider(value: Any, name: str, *, require_quota: bool) -> ProviderRuntimeConfig:
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be an object")
    keys = value.get("api_keys")
    if not isinstance(keys, list) or not all(isinstance(item, str) and item.strip() for item in keys):
        raise ConfigError(f"{name}.api_keys must be a non-empty string array")
    if len(keys) != len(set(keys)):
        raise ConfigError(f"{name}.api_keys contains duplicates")
    concurrency = _require_int(
        value.get("max_upstream_concurrency"),
        f"{name}.max_upstream_concurrency",
    )
    cooldown = value.get("rate_limit_cooldown_seconds", 30)
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)) or cooldown < 0:
        raise ConfigError(f"{name}.rate_limit_cooldown_seconds must be >= 0")
    rpm = value.get("rpm_limit")
    tpm = value.get("tpm_limit")
    scope = value.get("rate_limit_scope", "shared")
    if scope not in {None, "shared", "per_token"}:
        raise ConfigError(f"{name}.rate_limit_scope must be shared or per_token")
    if name == "embedding":
        if rpm is None or tpm is None:
            raise ConfigError("embedding.rpm_limit and embedding.tpm_limit are required")
        rpm = _require_int(rpm, "embedding.rpm_limit", 1)
        tpm = _require_int(tpm, "embedding.tpm_limit", 1)
    return ProviderRuntimeConfig(
        api_keys=keys,
        max_upstream_concurrency=concurrency,
        rate_limit_cooldown_seconds=float(cooldown),
        rpm_limit=rpm,
        tpm_limit=tpm,
        rate_limit_scope=scope or "shared",
        quota_reset_time=value.get("quota_reset_time", "00:00") if require_quota else "",
        quota_reset_timezone=value.get("quota_reset_timezone", "Asia/Shanghai") if require_quota else "",
        quota_fallback_probe_interval_seconds=float(
            value.get("quota_fallback_probe_interval_seconds", 3600)
        )
        if require_quota
        else 0.0,
    )


def parse_runtime_config(raw: dict[str, Any]) -> RuntimeConfig:
    if not isinstance(raw, dict):
        raise ConfigError("runtime config must be a JSON object")
    version = _require_int(raw.get("schema_version"), "schema_version", 1)
    revision = _require_int(raw.get("revision"), "revision", 1)
    allowed = {"schema_version", "revision", "llm", "embedding"}
    if set(raw) - allowed:
        raise ConfigError("unknown top-level runtime config field")
    return RuntimeConfig(
        schema_version=version,
        revision=revision,
        llm=_parse_provider(raw.get("llm"), "llm", require_quota=True),
        embedding=_parse_provider(raw.get("embedding"), "embedding", require_quota=False),
        raw=raw,
    )


def load_runtime_config(path: str | Path) -> RuntimeConfig:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read runtime config: {exc}") from exc
    return parse_runtime_config(raw)


def next_quota_reset_epoch(
    reset_time: str, timezone_name: str, wall_clock: Callable[[], datetime] | None = None
) -> float:
    hour, minute = map(int, reset_time.split(":", 1))
    timezone = ZoneInfo(timezone_name)
    now = wall_clock() if wall_clock else datetime.now(timezone)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate.timestamp()


class RuntimeStateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def save(self, pool: KeyPool) -> None:
        with self._lock, pool._lock:
            payload = {
                "version": 1,
                "keys": [
                    {
                        "key_id": record.key_id,
                        "generation": record.generation,
                        "state": record.state.value,
                        "inflight": record.inflight,
                        "state_until": record.state_until,
                        "next_probe_at": record.next_probe_at,
                    }
                    for record in pool._records.values()
                ]
            }
            temporary = self.path.with_suffix(".tmp")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)

    def load(self, pool: KeyPool) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"cannot read proxy state: {exc}") from exc
        with pool._lock:
            for item in payload.get("keys", []):
                record = next(
                    (r for r in pool._records.values() if r.key_id == item.get("key_id")),
                    None,
                )
                if record is None or record.generation != item.get("generation"):
                    continue
                record.state = KeyState(item.get("state", KeyState.ACTIVE.value))
                record.state_until = float(item.get("state_until", 0.0))
                record.next_probe_at = item.get("next_probe_at")


class HotReloadConfigWatcher:
    def __init__(
        self,
        path: str | Path,
        interval_seconds: float,
        on_change: Callable[[RuntimeConfig], None],
        stop_event: threading.Event,
    ) -> None:
        self.path = Path(path)
        self.interval_seconds = interval_seconds
        self.on_change = on_change
        self.stop_event = stop_event
        self.applied_revision = 0
        self.reload_successes = 0
        self.reload_failures = 0
        self.last_error: str | None = None
        self.last_reload_at: float | None = None
        self._last_signature: tuple[int, int] | None = None

    def poll_once(self) -> bool:
        try:
            stat = self.path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            if signature == self._last_signature:
                return False
            config = load_runtime_config(self.path)
            if config.revision <= self.applied_revision:
                raise ConfigError("runtime config revision must increase")
            self.on_change(config)
            self.applied_revision = config.revision
            self.reload_successes += 1
            self.last_reload_at = time.time()
            self.last_error = None
            self._last_signature = signature
            return True
        except Exception as exc:
            self.reload_failures += 1
            self.last_error = str(exc)
            return False

    def run(self) -> None:
        while not self.stop_event.wait(self.interval_seconds):
            self.poll_once()

    def snapshot(self) -> dict[str, Any]:
        return {
            "applied_revision": self.applied_revision,
            "reload_successes": self.reload_successes,
            "reload_failures": self.reload_failures,
            "last_reload_at": self.last_reload_at,
            "last_error": self.last_error,
        }
