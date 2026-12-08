"""Thread-safe counters for response cache behavior."""

from __future__ import annotations

import threading
from typing import Any


class CacheMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.lookups = 0
        self.hits = 0
        self.misses = 0
        self.bypasses = 0
        self.refreshes = 0
        self.read_errors = 0
        self.write_eligible = 0
        self.write_inserted = 0
        self.write_existing = 0
        self.write_replaced = 0
        self.write_dropped = 0
        self.write_errors = 0
        self.lookup_elapsed_ms = 0.0

    def bypass(self) -> None:
        with self._lock:
            self.bypasses += 1

    def refresh(self) -> None:
        with self._lock:
            self.refreshes += 1

    def lookup(self, *, hit: bool, elapsed_ms: float) -> None:
        with self._lock:
            self.lookups += 1
            self.lookup_elapsed_ms += max(0.0, elapsed_ms)
            if hit:
                self.hits += 1
            else:
                self.misses += 1

    def read_error(self) -> None:
        with self._lock:
            self.read_errors += 1

    def write_candidate(self) -> None:
        with self._lock:
            self.write_eligible += 1

    def write_result(self, kind: str) -> None:
        with self._lock:
            if kind == "inserted":
                self.write_inserted += 1
            elif kind == "existing":
                self.write_existing += 1
            elif kind == "replaced":
                self.write_replaced += 1
            else:
                raise ValueError(f"unknown cache write result: {kind}")

    def drop_write(self) -> None:
        with self._lock:
            self.write_dropped += 1

    def write_error(self) -> None:
        with self._lock:
            self.write_errors += 1

    def reset(self) -> None:
        with self._lock:
            self.lookups = 0
            self.hits = 0
            self.misses = 0
            self.bypasses = 0
            self.refreshes = 0
            self.read_errors = 0
            self.write_eligible = 0
            self.write_inserted = 0
            self.write_existing = 0
            self.write_replaced = 0
            self.write_dropped = 0
            self.write_errors = 0
            self.lookup_elapsed_ms = 0.0

    def snapshot(
        self,
        *,
        pending_writes: int,
        mode: str,
    ) -> dict[str, Any]:
        with self._lock:
            accounted = (
                self.write_inserted + self.write_existing + self.write_replaced
            )
            balanced = self.write_eligible == accounted
            complete = (
                pending_writes == 0
                and self.read_errors == 0
                and self.write_dropped == 0
                and self.write_errors == 0
                and balanced
            )
            average_lookup = (
                self.lookup_elapsed_ms / self.lookups if self.lookups else 0.0
            )
            return {
                "mode": mode,
                "required": mode == "read-write-required",
                "lookups": self.lookups,
                "hits": self.hits,
                "misses": self.misses,
                "bypasses": self.bypasses,
                "refreshes": self.refreshes,
                "read_errors": self.read_errors,
                "write_eligible": self.write_eligible,
                "write_inserted": self.write_inserted,
                "write_existing": self.write_existing,
                "write_replaced": self.write_replaced,
                "write_dropped": self.write_dropped,
                "write_errors": self.write_errors,
                "pending_writes": max(0, int(pending_writes)),
                "lookup_elapsed_ms": self.lookup_elapsed_ms,
                "lookup_avg_ms": average_lookup,
                "balanced": balanced,
                "complete": complete,
            }
