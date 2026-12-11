"""Persistent SQLite response cache with one writer and multiple readers."""

from __future__ import annotations

import logging
import os
import queue
import random
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .cache_metrics import CacheMetrics
from .cache_profiles import CacheRequestIdentity
from .schema import (
    INSERT_RESPONSE_SQL,
    REPLACE_RESPONSE_SQL,
    SELECT_V1_SQL,
    SELECT_V2_SQL,
    SELECT_V3_SQL,
    SQLITE_BUSY_RETRIES,
    CachedResponse,
    CacheStoreOptions,
    CacheWriteItem,
    CacheWriteMetadata,
    CorruptCacheRowError,
    canonical_sha256,
    decode_cache_row,
    encode_row_tuple,
    initialize_cache_schema,
    is_sqlite_busy_error,
    open_cache_connection,
)

LOGGER = logging.getLogger(__name__)
_STOP = object()


def _sanitize_elapsed_ms(value: float | None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    return numeric if numeric >= 0.0 else None


class ResponseCacheStore:
    """SQLite response cache whose only hit path is a complete canonical cache key."""

    def __init__(
        self,
        path: str | Path,
        *,
        options: CacheStoreOptions | None = None,
        metrics: CacheMetrics | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        resolved = options or CacheStoreOptions()
        resolved.validate()
        self.path = Path(path).resolve()
        self.read_only = bool(resolved.read_only)
        if not self.read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.path.parent.chmod(0o700)
        self.reader_connections = int(resolved.reader_connections)
        self.writer_queue_size = int(resolved.writer_queue_size)
        self.zlib_level = int(resolved.zlib_level)
        self.busy_timeout_seconds = int(resolved.busy_timeout_ms) / 1000.0
        self.write_wait_seconds = float(resolved.write_wait_seconds)
        self.allow_self_heal = False if self.read_only else bool(resolved.allow_self_heal)
        self.start_writer = False if self.read_only else bool(resolved.start_writer)
        self.metrics = metrics or CacheMetrics()
        self._now = now
        self._closed = False
        self._lifecycle = threading.Lock()
        self._writer_queue: queue.Queue[Any] = queue.Queue(self.writer_queue_size)
        self._readers: queue.Queue[sqlite3.Connection] = queue.Queue()

        self._schema_state = initialize_cache_schema(
            self.path,
            busy_timeout_seconds=self.busy_timeout_seconds,
            read_only=self.read_only,
        )
        if not self._schema_state.missing_readonly_db:
            for _ in range(self.reader_connections):
                self._readers.put(self._open_connection(read_only=True))

        self._writer_thread: threading.Thread | None = None
        if self.start_writer:
            self._writer_thread = threading.Thread(
                target=self._writer_loop,
                name="llm-response-cache-writer",
                daemon=True,
            )
            self._writer_thread.start()

    def _open_connection(self, *, read_only: bool) -> sqlite3.Connection:
        return open_cache_connection(
            self.path,
            busy_timeout_seconds=self.busy_timeout_seconds,
            read_only=read_only,
        )

    def evict_corrupt_row(self, cache_key: bytes) -> bool:
        """Delete a confirmed-corrupt row when the store is writable and self-heal is enabled."""
        if self.read_only or not self.allow_self_heal:
            return False
        try:
            connection = self._open_connection(read_only=False)
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DELETE FROM llm_responses WHERE cache_key = ?", (cache_key,))
                connection.commit()
                return True
            except sqlite3.Error as exc:
                LOGGER.warning("Failed to evict corrupt cache row: %s", exc)
                try:
                    connection.rollback()
                except sqlite3.Error as rollback_exc:
                    LOGGER.debug("Rollback after eviction failure failed: %s", rollback_exc)
                return False
            finally:
                connection.close()
        except sqlite3.Error as exc:
            LOGGER.warning("Failed to open cache connection for eviction: %s", exc)
            return False

    @property
    def pending_writes(self) -> int:
        """Return number of queued writes waiting for persistence."""
        return self._writer_queue.qsize()

    def _select_row(
        self, connection: sqlite3.Connection, cache_key: bytes
    ) -> tuple[Any, ...] | None:
        if self._schema_state.has_v3_provenance and self._schema_state.has_v2_provenance:
            return connection.execute(SELECT_V3_SQL, (cache_key,)).fetchone()
        if self._schema_state.has_v2_provenance:
            row = connection.execute(SELECT_V2_SQL, (cache_key,)).fetchone()
            return (*row, "", "") if row is not None else None
        row = connection.execute(SELECT_V1_SQL, (cache_key,)).fetchone()
        return (*row, "", "", None, "", "") if row is not None else None

    def _should_heal(self, allow_self_heal: bool | None) -> bool:
        if allow_self_heal is None:
            return self.allow_self_heal
        return self.allow_self_heal and allow_self_heal

    def lookup(
        self,
        cache_key: bytes,
        *,
        expected_source_count: int | None = None,
        allow_self_heal: bool | None = None,
    ) -> CachedResponse | None:
        """Look up one response by complete canonical cache_key."""
        started = time.monotonic()
        if self._schema_state.missing_readonly_db:
            self.metrics.lookup(hit=False, elapsed_ms=(time.monotonic() - started) * 1000.0)
            return None
        hit = False
        corrupt_row = False
        connection: sqlite3.Connection | None = None
        try:
            connection = self._readers.get(timeout=self.busy_timeout_seconds)
            row = self._select_row(connection, cache_key)
            if row is None:
                return None
            decoded = decode_cache_row(row, expected_source_count=expected_source_count)
            hit = True
            return decoded
        except queue.Empty:
            self.metrics.read_error()
            return None
        except (CorruptCacheRowError, zlib.error):
            self.metrics.read_error()
            corrupt_row = True
            return None
        except (ValueError, OSError, sqlite3.Error):
            self.metrics.read_error()
            return None
        finally:
            if connection is not None:
                self._readers.put(connection)
            if corrupt_row and self._should_heal(allow_self_heal):
                self.evict_corrupt_row(cache_key)
            self.metrics.lookup(hit=hit, elapsed_ms=(time.monotonic() - started) * 1000.0)

    def _build_write_item(
        self,
        identity: CacheRequestIdentity,
        normalized_body: bytes,
        metadata: CacheWriteMetadata,
    ) -> CacheWriteItem | None:
        self.metrics.write_candidate()
        try:
            response_blob = zlib.compress(normalized_body, level=self.zlib_level)
        except zlib.error:
            self.metrics.write_error()
            return None
        return CacheWriteItem(
            cache_key=identity.cache_key,
            profile_id=identity.profile.profile_id,
            system_context_sha256=identity.system_context_sha256,
            user_input_sha256=identity.user_input_sha256,
            request_semantics_sha256=identity.request_semantics_sha256,
            response_blob=response_blob,
            response_sha256=canonical_sha256(normalized_body),
            raw_size=len(normalized_body),
            source_count=identity.source_count,
            created_at=int(self._now()),
            upstream_id=str(metadata.upstream_id or ""),
            provider_model=str(metadata.provider_model or ""),
            orig_upstream_elapsed_ms=_sanitize_elapsed_ms(metadata.orig_upstream_elapsed_ms),
            upstream_url=str(metadata.upstream_url or ""),
            logical_model_id=str(identity.logical_model_id or identity.canonical_model_id),
            replace=bool(metadata.replace),
        )

    def _open_writable_with_retry(self) -> sqlite3.Connection | None:
        for attempt in range(SQLITE_BUSY_RETRIES):
            try:
                return self._open_connection(read_only=False)
            except sqlite3.Error as exc:
                if is_sqlite_busy_error(exc) and attempt + 1 < SQLITE_BUSY_RETRIES:
                    time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
                    continue
                return None
        return None

    def put_sync(
        self,
        identity: CacheRequestIdentity,
        normalized_body: bytes,
        *,
        metadata: CacheWriteMetadata | None = None,
    ) -> bool:
        """Persist one cache row synchronously using a short busy-retried transaction."""
        if self.read_only:
            return False
        item = self._build_write_item(identity, normalized_body, metadata or CacheWriteMetadata())
        if item is None:
            return False
        with self._lifecycle:
            if self._closed:
                self.metrics.drop_write()
                return False
        connection = self._open_writable_with_retry()
        if connection is None:
            self.metrics.write_error()
            return False
        try:
            return self._write_batch(connection, [item])
        finally:
            try:
                connection.close()
            except sqlite3.Error as close_exc:
                LOGGER.debug("Failed closing sync cache connection: %s", close_exc)

    def enqueue(
        self,
        identity: CacheRequestIdentity,
        normalized_body: bytes,
        *,
        metadata: CacheWriteMetadata | None = None,
    ) -> bool:
        """Enqueue one cache write for background persistence (or write sync if no writer)."""
        if self.read_only:
            return False
        resolved_meta = metadata or CacheWriteMetadata()
        if self._writer_thread is None:
            return self.put_sync(identity, normalized_body, metadata=resolved_meta)
        item = self._build_write_item(identity, normalized_body, resolved_meta)
        if item is None:
            return False
        with self._lifecycle:
            if self._closed:
                self.metrics.drop_write()
                return False
            try:
                if self.write_wait_seconds:
                    self._writer_queue.put(item, timeout=self.write_wait_seconds)
                else:
                    self._writer_queue.put_nowait(item)
                return True
            except queue.Full:
                self.metrics.drop_write()
                return False

    def _writer_loop(self) -> None:
        connection = self._open_connection(read_only=False)
        try:
            while True:
                first = self._writer_queue.get()
                if first is _STOP:
                    self._writer_queue.task_done()
                    return
                batch = [first]
                stopping = False
                while len(batch) < 64:
                    try:
                        item = self._writer_queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is _STOP:
                        stopping = True
                        break
                    batch.append(item)
                self._write_batch(connection, batch)
                for _ in batch:
                    self._writer_queue.task_done()
                if stopping:
                    self._writer_queue.task_done()
                    return
        finally:
            connection.close()

    @staticmethod
    def _commit_batch(
        connection: sqlite3.Connection,
        batch: list[CacheWriteItem],
    ) -> tuple[int, int, int]:
        connection.execute("BEGIN IMMEDIATE")
        inserted = 0
        existing = 0
        replaced = 0
        for item in batch:
            row = encode_row_tuple(item)
            if item.replace:
                connection.execute(REPLACE_RESPONSE_SQL, row)
                replaced += 1
            else:
                before_changes = connection.total_changes
                connection.execute(INSERT_RESPONSE_SQL, row)
                if connection.total_changes > before_changes:
                    inserted += 1
                else:
                    existing += 1
        connection.commit()
        return inserted, existing, replaced

    def _record_batch_metrics(self, inserted: int, existing: int, replaced: int) -> None:
        for _ in range(inserted):
            self.metrics.write_result("inserted")
        for _ in range(existing):
            self.metrics.write_result("existing")
        for _ in range(replaced):
            self.metrics.write_result("replaced")

    def _write_batch(
        self,
        connection: sqlite3.Connection,
        batch: list[CacheWriteItem],
    ) -> bool:
        for attempt in range(SQLITE_BUSY_RETRIES):
            try:
                inserted, existing, replaced = self._commit_batch(connection, batch)
                self._record_batch_metrics(inserted, existing, replaced)
                return True
            except sqlite3.Error as exc:
                try:
                    connection.rollback()
                except sqlite3.Error as rollback_exc:
                    LOGGER.debug("Rollback after batch write error failed: %s", rollback_exc)
                if is_sqlite_busy_error(exc) and attempt + 1 < SQLITE_BUSY_RETRIES:
                    time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
                    continue
                for _ in batch:
                    self.metrics.write_error()
                return False
        return False

    def close(self, *, timeout_seconds: float = 30.0) -> None:
        """Drain queued writes, stop the writer thread, and close all reader connections."""
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
        writer = self._writer_thread
        if writer is not None:
            deadline = time.monotonic() + max(0.5, float(timeout_seconds))
            while writer.is_alive() and time.monotonic() < deadline:
                remaining = max(0.01, min(0.2, deadline - time.monotonic()))
                try:
                    self._writer_queue.put(_STOP, timeout=remaining)
                    break
                except queue.Full:
                    continue
            if writer.is_alive():
                writer.join(timeout=max(0.0, deadline - time.monotonic()))
        while True:
            try:
                connection = self._readers.get_nowait()
            except queue.Empty:
                break
            connection.close()
        if not self.read_only:
            for suffix in ("-wal", "-shm"):
                try:
                    os.chmod(Path(f"{self.path}{suffix}"), 0o600)
                except FileNotFoundError:
                    continue


def row_audit_payload(identity: CacheRequestIdentity) -> dict[str, Any]:
    """Small audit projection used by tests and operational diagnostics."""
    return {
        "cache_key_sha256": identity.cache_key.hex(),
        "profile_id": identity.profile.profile_id,
        "canonical_model_id": identity.canonical_model_id,
        "logical_model_id": identity.logical_model_id,
        "cache_namespace": identity.cache_namespace,
        "system_context_sha256": identity.system_context_sha256.hex(),
        "user_input_sha256": identity.user_input_sha256.hex(),
        "request_semantics_sha256": identity.request_semantics_sha256.hex(),
        "source_count": identity.source_count,
    }


__all__ = [
    "CacheStoreOptions",
    "CacheWriteMetadata",
    "CachedResponse",
    "ResponseCacheStore",
    "canonical_sha256",
    "row_audit_payload",
]
