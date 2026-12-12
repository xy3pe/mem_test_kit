"""Thread-safe key pool, key leases, and persistent key state store."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval_gateway.config.schema import LLMUpstream
from mem_eval_gateway.shared import atomic_write_json

from .models import (
    AdmissionTimeout,
    KeyRecord,
    KeySpec,
    KeyState,
    NoKeyAvailable,
    key_specs_from_items,
)


@dataclass
class KeyLease:
    """RAII-style lease referencing one active inflight slot on a KeyRecord."""

    pool: KeyPool
    record: KeyRecord
    released: bool = False

    def release(self) -> None:
        """Release the inflight slot back to the pool once."""
        if not self.released:
            self.pool.release(self.record)
            self.released = True


class KeyPool:
    """Thread-safe least-inflight key pool with per-key caps and draining."""

    def __init__(
        self,
        keys: Sequence[str | KeySpec],
        *,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        specs = key_specs_from_items(keys)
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

    def _validate_unchanged_bindings_locked(self, specs: tuple[KeySpec, ...]) -> None:
        for spec in specs:
            current = self._records.get(spec.id)
            if current is not None and (
                current.spec.value != spec.value
                or self._upstream_identity(current.spec.upstream)
                != self._upstream_identity(spec.upstream)
            ):
                raise ValueError(f"credential {spec.id!r} changed without a new id")

    def replace_config(self, keys: Sequence[str | KeySpec]) -> None:
        """Hot-replace the configured key set, draining removed inflight keys."""
        specs = key_specs_from_items(keys)
        with self._condition:
            self._validate_unchanged_bindings_locked(specs)
            new_ids = {spec.id for spec in specs}
            current_ids = set(self._records)
            if new_ids != current_ids:
                self._generation += 1
            for key_id in current_ids - new_ids:
                removed = self._records[key_id]
                if removed.inflight:
                    removed.state = KeyState.DRAINING
                else:
                    self._remove_locked(key_id)
            for spec in specs:
                record = self._records.get(spec.id)
                if record is None:
                    self._add_locked(spec)
                else:
                    if record.state == KeyState.DRAINING:
                        record.state = KeyState.ACTIVE
                    record.spec = spec
            self._order = [spec.id for spec in specs if spec.id in self._records]
            self._cursor = 0
            self._condition.notify_all()

    def _remove_locked(self, key_id: str) -> None:
        self._records.pop(key_id, None)
        if key_id in self._order:
            self._order.remove(key_id)
        self._removed_total += 1

    @staticmethod
    def _upstream_identity(upstream: LLMUpstream | None) -> tuple[str, str, str, str] | None:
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

    def _group_inflight_locked(self, secret_value: str) -> int:
        return sum(
            item.inflight for item in self._records.values() if item.spec.value == secret_value
        )

    def _is_eligible_locked(
        self,
        key_id: str,
        max_inflight_per_key: int,
        excluded: set[str],
        eligible_filter: Callable[[KeyRecord], bool] | None,
    ) -> bool:
        if key_id in excluded:
            return False
        record = self._records[key_id]
        if record.state != KeyState.ACTIVE:
            return False
        cap = record.spec.max_inflight or max_inflight_per_key
        if self._group_inflight_locked(record.spec.value) >= cap:
            return False
        return eligible_filter is None or eligible_filter(record)

    def _choose_locked(
        self,
        max_inflight_per_key: int,
        excluded: set[str] | None = None,
        eligible_filter: Callable[[KeyRecord], bool] | None = None,
    ) -> KeyRecord | None:
        self._recover_expired_locked()
        excluded_values = excluded or set()
        eligible: set[str] = set()
        for key_id in self._order:
            if self._is_eligible_locked(
                key_id, max_inflight_per_key, excluded_values, eligible_filter
            ):
                eligible.add(key_id)
        if not eligible:
            return None
        minimum = min(
            self._group_inflight_locked(self._records[key_id].spec.value) for key_id in eligible
        )
        tied = {
            key_id
            for key_id in eligible
            if self._group_inflight_locked(self._records[key_id].spec.value) == minimum
        }
        start = self._cursor % len(self._order)
        for offset in range(len(self._order)):
            candidate = self._order[(start + offset) % len(self._order)]
            if candidate in tied:
                self._cursor = (self._order.index(candidate) + 1) % len(self._order)
                return self._records[candidate]
        return None

    def _active_and_cooling_locked(
        self,
        eligible_filter: Callable[[KeyRecord], bool] | None,
    ) -> tuple[bool, list[float]]:
        has_active = False
        cooling_until: list[float] = []
        for item in self._records.values():
            if eligible_filter is not None and not eligible_filter(item):
                continue
            if item.state == KeyState.ACTIVE:
                has_active = True
            elif item.state == KeyState.COOLING:
                cooling_until.append(item.cooling_until)
        return has_active, cooling_until

    def acquire(
        self,
        *,
        max_inflight_per_key: int,
        timeout_seconds: float,
        excluded: set[str] | None = None,
        eligible_filter: Callable[[KeyRecord], bool] | None = None,
    ) -> KeyLease:
        """Acquire a least-inflight key lease or raise NoKeyAvailable / AdmissionTimeout."""
        deadline = self._now() + max(0.0, timeout_seconds)
        with self._condition:
            while True:
                record = self._choose_locked(max_inflight_per_key, excluded, eligible_filter)
                if record is not None:
                    record.inflight += 1
                    return KeyLease(self, record)
                now = self._now()
                has_active, cooling_until = self._active_and_cooling_locked(eligible_filter)
                if not has_active and not cooling_until:
                    raise NoKeyAvailable()
                remaining = deadline - now
                if remaining <= 0:
                    raise AdmissionTimeout("timed out waiting for an upstream key slot")
                wait_seconds = min(remaining, 0.25)
                if cooling_until:
                    wait_seconds = min(wait_seconds, max(0.01, min(cooling_until) - now))
                self._condition.wait(timeout=wait_seconds)

    def acquire_quota_probe(self, record: KeyRecord) -> KeyLease | None:
        """Transition a QUOTA_EXCEEDED key into PROBING and reserve one inflight slot."""
        with self._condition:
            if record.state != KeyState.QUOTA_EXCEEDED:
                return None
            record.state = KeyState.PROBING
            record.inflight += 1
            return KeyLease(self, record)

    def release(self, record: KeyRecord) -> None:
        """Decrement inflight count and finalize removal of drained keys."""
        with self._condition:
            record.inflight = max(0, record.inflight - 1)
            if record.state == KeyState.DRAINING and record.inflight == 0:
                self._remove_locked(record.spec.id)
            self._condition.notify_all()

    def mark_rate_limited(self, record: KeyRecord, cooldown_seconds: float) -> bool:
        """Put a key into COOLING; return True only on the first transition into COOLING."""
        with self._condition:
            if record.state not in {KeyState.ACTIVE, KeyState.COOLING, KeyState.PROBING}:
                return False
            transitioned = record.state != KeyState.COOLING
            record.state = KeyState.COOLING
            record.cooling_until = self._now() + max(0.0, cooldown_seconds)
            record.next_probe_at = None
            record.probe_failed = False
            self._condition.notify_all()
            return transitioned

    def mark_quota_exceeded(self, record: KeyRecord, next_probe_at: float) -> bool:
        """Mark a key QUOTA_EXCEEDED with its next scheduled probe time."""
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
        """Return a failed probe key back to QUOTA_EXCEEDED with a new retry deadline."""
        with self._condition:
            record.state = KeyState.QUOTA_EXCEEDED
            record.next_probe_at = next_probe_at
            record.probe_failed = True
            self._condition.notify_all()

    def mark_active(self, record: KeyRecord) -> None:
        """Mark a key ACTIVE and clear cooldown/probe metadata."""
        with self._condition:
            record.state = KeyState.ACTIVE
            record.cooling_until = 0.0
            record.next_probe_at = None
            record.probe_failed = False
            self._condition.notify_all()

    def mark_exhausted(self, record: KeyRecord) -> bool:
        """Permanently mark a key EXHAUSTED unless already EXHAUSTED or DRAINING."""
        with self._condition:
            if record.state in {KeyState.EXHAUSTED, KeyState.DRAINING}:
                return False
            record.state = KeyState.EXHAUSTED
            record.next_probe_at = None
            self._condition.notify_all()
            return True

    def recover_states(self, states: set[KeyState]) -> int:
        """Recover all keys in the given states back to ACTIVE."""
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

    @staticmethod
    def _is_probe_due(record: KeyRecord, now: float) -> bool:
        return (
            record.state == KeyState.QUOTA_EXCEEDED
            and record.next_probe_at is not None
            and now >= record.next_probe_at
        )

    def due_quota_keys(self) -> list[KeyRecord]:
        """Return QUOTA_EXCEEDED records whose probe deadline has elapsed."""
        with self._condition:
            now = self._now()
            return [r for r in self._records.values() if self._is_probe_due(r, now)]

    def snapshot(self) -> dict[str, Any]:
        """Return non-sensitive live key pool counts and per-key metadata."""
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
        """Serialize non-sensitive key states with wall-clock timestamps for persistence."""
        with self._condition:
            now_monotonic = self._now()
            now_wall = time.time()
            keys = [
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
                for record in self._records.values()
            ]
            return {"schema_version": 1, "keys": keys}

    def _find_matching_record_locked(self, key_id: Any, generation: Any) -> KeyRecord | None:
        for current in self._records.values():
            if current.key_id == key_id and current.generation == generation:
                return current
        return None

    def _restore_item_locked(
        self,
        item: Mapping[str, Any],
        now_monotonic: float,
        now_wall: float,
    ) -> None:
        record = self._find_matching_record_locked(item.get("key_id"), item.get("generation"))
        if record is None:
            return
        try:
            state = KeyState(item.get("state", KeyState.ACTIVE.value))
        except ValueError:
            return
        if state == KeyState.PROBING:
            state = KeyState.QUOTA_EXCEEDED
        record.state = state
        cooling_wall = item.get("cooling_until_wall")
        if isinstance(cooling_wall, (int, float)):
            record.cooling_until = now_monotonic + max(0.0, float(cooling_wall) - now_wall)
        probe_wall = item.get("next_probe_at_wall")
        if isinstance(probe_wall, (int, float)):
            record.next_probe_at = now_monotonic + max(0.0, float(probe_wall) - now_wall)
        record.probe_failed = bool(item.get("probe_failed", False))

    def restore_state(self, payload: Mapping[str, Any]) -> None:
        """Restore persisted key states matching both key_id and generation."""
        items = payload.get("keys")
        if not isinstance(items, list):
            raise ValueError("key state keys must be a list")
        with self._condition:
            now_monotonic = self._now()
            now_wall = time.time()
            for item in items:
                if isinstance(item, Mapping):
                    self._restore_item_locked(item, now_monotonic, now_wall)


class KeyStateStore:
    """Atomic JSON persistence for non-sensitive KeyPool state."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def save(self, pool: KeyPool) -> None:
        """Persist current pool state atomically."""
        with self._lock:
            atomic_write_json(self.path, pool.export_state())

    def load(self, pool: KeyPool) -> None:
        """Restore pool state if the state file exists."""
        if not self.path.exists():
            return
        with self._lock:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            pool.restore_state(payload)
