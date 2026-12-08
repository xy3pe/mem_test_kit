"""Persistent response cache with one writer and multiple readers."""

from __future__ import annotations

import hashlib
import os
import queue
import random
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .cache_metrics import CacheMetrics
from .cache_profiles import CACHE_DB_SCHEMA_VERSION, CacheRequestIdentity


_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_responses (
  cache_key BLOB PRIMARY KEY,
  schema_version INTEGER NOT NULL,
  profile_id TEXT NOT NULL,
  system_context_sha256 BLOB NOT NULL,
  user_input_sha256 BLOB NOT NULL,
  request_semantics_sha256 BLOB NOT NULL,
  response_codec TEXT NOT NULL,
  response_blob BLOB NOT NULL,
  response_sha256 BLOB NOT NULL,
  raw_size INTEGER NOT NULL,
  source_count INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  upstream_id TEXT NOT NULL DEFAULT '',
  provider_model TEXT NOT NULL DEFAULT '',
  orig_upstream_elapsed_ms REAL
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS llm_responses_prompt_input
  ON llm_responses(profile_id, system_context_sha256, user_input_sha256);
"""

_PROVENANCE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("upstream_id", "TEXT NOT NULL DEFAULT ''"),
    ("provider_model", "TEXT NOT NULL DEFAULT ''"),
    ("orig_upstream_elapsed_ms", "REAL"),
)

_INSERT = """
INSERT OR IGNORE INTO llm_responses(
  cache_key,
  schema_version,
  profile_id,
  system_context_sha256,
  user_input_sha256,
  request_semantics_sha256,
  response_codec,
  response_blob,
  response_sha256,
  raw_size,
  source_count,
  created_at,
  upstream_id,
  provider_model,
  orig_upstream_elapsed_ms
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_REPLACE = """
INSERT OR REPLACE INTO llm_responses(
  cache_key,
  schema_version,
  profile_id,
  system_context_sha256,
  user_input_sha256,
  request_semantics_sha256,
  response_codec,
  response_blob,
  response_sha256,
  raw_size,
  source_count,
  created_at,
  upstream_id,
  provider_model,
  orig_upstream_elapsed_ms
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_STOP = object()
_SQLITE_BUSY_RETRIES = 5


class _CorruptCacheRowError(ValueError):
    """Raised when a cached row's stored payload fails integrity checks."""


def _is_busy_error(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


@dataclass(frozen=True)
class CachedResponse:
    body: bytes
    source_count: int
    created_at: int = 0
    upstream_id: str = ""
    provider_model: str = ""
    orig_upstream_elapsed_ms: float | None = None


@dataclass(frozen=True)
class _CacheWrite:
    cache_key: bytes
    profile_id: str
    system_context_sha256: bytes
    user_input_sha256: bytes
    request_semantics_sha256: bytes
    response_blob: bytes
    response_sha256: bytes
    raw_size: int
    source_count: int
    created_at: int
    upstream_id: str = ""
    provider_model: str = ""
    orig_upstream_elapsed_ms: float | None = None
    replace: bool = False


class ResponseCacheStore:
    """SQLite response cache whose only hit path is a complete cache key."""

    def __init__(
        self,
        path: str | Path,
        *,
        reader_connections: int = 2,
        writer_queue_size: int = 2048,
        zlib_level: int = 3,
        busy_timeout_ms: int = 30000,
        write_wait_seconds: float = 5.0,
        read_only: bool = False,
        allow_self_heal: bool = True,
        start_writer: bool = True,
        metrics: CacheMetrics | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        if not 1 <= int(reader_connections) <= 32:
            raise ValueError("reader_connections must be between 1 and 32")
        if int(writer_queue_size) <= 0:
            raise ValueError("writer_queue_size must be positive")
        if not 0 <= int(zlib_level) <= 9:
            raise ValueError("zlib_level must be between 0 and 9")
        if int(busy_timeout_ms) <= 0:
            raise ValueError("busy_timeout_ms must be positive")
        if float(write_wait_seconds) < 0:
            raise ValueError("write_wait_seconds must be non-negative")

        self.path = Path(path).resolve()
        self.read_only = bool(read_only)
        if not self.read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.path.parent.chmod(0o700)
        self.reader_connections = int(reader_connections)
        self.writer_queue_size = int(writer_queue_size)
        self.zlib_level = int(zlib_level)
        self.busy_timeout_seconds = int(busy_timeout_ms) / 1000.0
        self.write_wait_seconds = float(write_wait_seconds)
        self.allow_self_heal = False if self.read_only else bool(allow_self_heal)
        self.start_writer = False if self.read_only else bool(start_writer)
        self.metrics = metrics or CacheMetrics()
        self._now = now
        self._closed = False
        self._missing_readonly_db = False
        self._has_provenance_columns = True
        self._lifecycle = threading.Lock()
        self._writer_queue: queue.Queue[Any] = queue.Queue(self.writer_queue_size)
        self._readers: queue.Queue[sqlite3.Connection] = queue.Queue()
        self._initialize_database()
        if not self._missing_readonly_db:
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
        uri = f"{self.path.as_uri()}?mode=ro" if read_only else self.path.as_uri()
        connection = sqlite3.connect(
            uri,
            uri=True,
            timeout=self.busy_timeout_seconds,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            connection.execute(
                f"PRAGMA busy_timeout={int(self.busy_timeout_seconds * 1000)}"
            )
            if read_only:
                connection.execute("PRAGMA query_only=ON")
        except Exception:
            connection.close()
            raise
        return connection

    def _initialize_database(self) -> None:
        if self.read_only:
            if not self.path.is_file():
                self._missing_readonly_db = True
                return
            connection = self._open_connection(read_only=True)
            try:
                version = int(
                    connection.execute("PRAGMA user_version").fetchone()[0]
                )
                if version not in {0, 1, CACHE_DB_SCHEMA_VERSION}:
                    raise RuntimeError(
                        f"unsupported response cache schema version: {version}"
                    )
                table_exists = (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_responses'"
                    ).fetchone()
                    is not None
                )
                if not table_exists:
                    self._missing_readonly_db = True
                else:
                    cols = {
                        str(row[1])
                        for row in connection.execute(
                            "PRAGMA table_info(llm_responses)"
                        ).fetchall()
                    }
                    self._has_provenance_columns = all(
                        name in cols for name, _ in _PROVENANCE_COLUMNS
                    )
            finally:
                connection.close()
            return
        last_error: sqlite3.Error | None = None
        for attempt in range(_SQLITE_BUSY_RETRIES):
            connection = self._open_connection(read_only=False)
            try:
                version = int(
                    connection.execute("PRAGMA user_version").fetchone()[0]
                )
                if version not in {0, 1, CACHE_DB_SCHEMA_VERSION}:
                    raise RuntimeError(
                        f"unsupported response cache schema version: {version}"
                    )
                table_exists = (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_responses'"
                    ).fetchone()
                    is not None
                )
                if version == 0 or not table_exists:
                    connection.execute("PRAGMA journal_mode=WAL")
                    connection.execute("PRAGMA synchronous=NORMAL")
                    connection.executescript(_SCHEMA)
                    connection.execute(
                        f"PRAGMA user_version={CACHE_DB_SCHEMA_VERSION}"
                    )
                elif version == 1:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        cols = {
                            str(row[1])
                            for row in connection.execute(
                                "PRAGMA table_info(llm_responses)"
                            ).fetchall()
                        }
                        for col_name, col_def in _PROVENANCE_COLUMNS:
                            if col_name not in cols:
                                connection.execute(
                                    f"ALTER TABLE llm_responses ADD COLUMN {col_name} {col_def}"
                                )
                        connection.execute(
                            f"PRAGMA user_version={CACHE_DB_SCHEMA_VERSION}"
                        )
                        connection.commit()
                    except Exception:
                        try:
                            connection.rollback()
                        except sqlite3.Error:
                            pass
                        raise
                self._has_provenance_columns = True
                break
            except sqlite3.Error as exc:
                last_error = exc
                if not _is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
                    raise
                time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
            finally:
                connection.close()
        else:
            if last_error is not None:
                raise last_error
        try:
            os.chmod(self.path, 0o600)
        except FileNotFoundError:
            pass

    def evict_corrupt_row(self, cache_key: bytes) -> bool:
        """Delete a confirmed-corrupt row when the store is writable and self-heal is enabled."""
        if self.read_only or not self.allow_self_heal:
            return False
        try:
            connection = self._open_connection(read_only=False)
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM llm_responses WHERE cache_key = ?", (cache_key,)
                )
                connection.commit()
                return True
            except sqlite3.Error:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                return False
            finally:
                connection.close()
        except sqlite3.Error:
            return False

    def _delete_corrupt_row(self, cache_key: bytes) -> None:
        self.evict_corrupt_row(cache_key)

    @property
    def pending_writes(self) -> int:
        return self._writer_queue.qsize()

    def lookup(
        self,
        cache_key: bytes,
        *,
        expected_source_count: int | None = None,
        allow_self_heal: bool | None = None,
    ) -> CachedResponse | None:
        started = time.monotonic()
        if self._missing_readonly_db:
            self.metrics.lookup(
                hit=False,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
            return None
        hit = False
        corrupt_row = False
        connection: sqlite3.Connection | None = None
        try:
            connection = self._readers.get(timeout=self.busy_timeout_seconds)
            if self._has_provenance_columns:
                row = connection.execute(
                    """
                    SELECT response_codec, response_blob, response_sha256, raw_size,
                           source_count, created_at, upstream_id, provider_model,
                           orig_upstream_elapsed_ms
                    FROM llm_responses
                    WHERE cache_key = ?
                    """,
                    (cache_key,),
                ).fetchone()
            else:
                base_row = connection.execute(
                    """
                    SELECT response_codec, response_blob, response_sha256, raw_size,
                           source_count, created_at
                    FROM llm_responses
                    WHERE cache_key = ?
                    """,
                    (cache_key,),
                ).fetchone()
                row = (*base_row, "", "", None) if base_row is not None else None
            if row is None:
                return None
            (
                codec,
                blob,
                expected_sha256,
                expected_size,
                source_count,
                created_at,
                upstream_id,
                provider_model,
                orig_upstream_elapsed_ms,
            ) = row
            if codec != "zlib-v1":
                raise ValueError(f"unsupported response codec: {codec!r}")
            body = zlib.decompress(blob)
            if len(body) != int(expected_size):
                raise _CorruptCacheRowError("cached response size mismatch")
            if canonical_sha256(body) != bytes(expected_sha256):
                raise _CorruptCacheRowError("cached response hash mismatch")
            if (
                expected_source_count is not None
                and int(source_count) != int(expected_source_count)
            ):
                raise ValueError("cached response source count mismatch")
            hit = True
            return CachedResponse(
                body=body,
                source_count=int(source_count),
                created_at=int(created_at or 0),
                upstream_id=str(upstream_id or ""),
                provider_model=str(provider_model or ""),
                orig_upstream_elapsed_ms=(
                    float(orig_upstream_elapsed_ms)
                    if orig_upstream_elapsed_ms is not None
                    else None
                ),
            )
        except queue.Empty:
            self.metrics.read_error()
            return None
        except (_CorruptCacheRowError, zlib.error):
            self.metrics.read_error()
            corrupt_row = True
            return None
        except (ValueError, OSError, sqlite3.Error):
            self.metrics.read_error()
            return None
        finally:
            if connection is not None:
                self._readers.put(connection)
            if corrupt_row and (
                self.allow_self_heal
                if allow_self_heal is None
                else (self.allow_self_heal and allow_self_heal)
            ):
                self.evict_corrupt_row(cache_key)
            self.metrics.lookup(
                hit=hit,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )

    def _build_write_item(
        self,
        identity: CacheRequestIdentity,
        normalized_body: bytes,
        *,
        replace: bool = False,
        upstream_id: str = "",
        provider_model: str = "",
        orig_upstream_elapsed_ms: float | None = None,
    ) -> _CacheWrite | None:
        self.metrics.write_candidate()
        try:
            response_blob = zlib.compress(normalized_body, level=self.zlib_level)
        except zlib.error:
            self.metrics.write_error()
            return None
        elapsed_val: float | None = None
        if (
            orig_upstream_elapsed_ms is not None
            and isinstance(orig_upstream_elapsed_ms, (int, float))
            and not isinstance(orig_upstream_elapsed_ms, bool)
            and float(orig_upstream_elapsed_ms) >= 0.0
        ):
            elapsed_val = float(orig_upstream_elapsed_ms)
        return _CacheWrite(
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
            upstream_id=str(upstream_id or ""),
            provider_model=str(provider_model or ""),
            orig_upstream_elapsed_ms=elapsed_val,
            replace=bool(replace),
        )

    def put_sync(
        self,
        identity: CacheRequestIdentity,
        normalized_body: bytes,
        *,
        replace: bool = False,
        upstream_id: str = "",
        provider_model: str = "",
        orig_upstream_elapsed_ms: float | None = None,
    ) -> bool:
        """Persist one cache row synchronously using a short busy-retried transaction."""
        if self.read_only:
            return False
        item = self._build_write_item(
            identity,
            normalized_body,
            replace=replace,
            upstream_id=upstream_id,
            provider_model=provider_model,
            orig_upstream_elapsed_ms=orig_upstream_elapsed_ms,
        )
        if item is None:
            return False
        with self._lifecycle:
            if self._closed:
                self.metrics.drop_write()
                return False
        connection: sqlite3.Connection | None = None
        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                connection = self._open_connection(read_only=False)
                break
            except sqlite3.Error as exc:
                if _is_busy_error(exc) and attempt + 1 < _SQLITE_BUSY_RETRIES:
                    time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
                    continue
                self.metrics.write_error()
                return False
        if connection is None:
            self.metrics.write_error()
            return False
        try:
            return self._write_batch(connection, [item])
        finally:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    def enqueue(
        self,
        identity: CacheRequestIdentity,
        normalized_body: bytes,
        *,
        replace: bool = False,
        upstream_id: str = "",
        provider_model: str = "",
        orig_upstream_elapsed_ms: float | None = None,
    ) -> bool:
        if self.read_only:
            return False
        if self._writer_thread is None:
            return self.put_sync(
                identity,
                normalized_body,
                replace=replace,
                upstream_id=upstream_id,
                provider_model=provider_model,
                orig_upstream_elapsed_ms=orig_upstream_elapsed_ms,
            )
        item = self._build_write_item(
            identity,
            normalized_body,
            replace=replace,
            upstream_id=upstream_id,
            provider_model=provider_model,
            orig_upstream_elapsed_ms=orig_upstream_elapsed_ms,
        )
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

    def _write_batch(
        self,
        connection: sqlite3.Connection,
        batch: list[_CacheWrite],
    ) -> bool:
        def _row_tuple(item: _CacheWrite) -> tuple[Any, ...]:
            return (
                item.cache_key,
                CACHE_DB_SCHEMA_VERSION,
                item.profile_id,
                item.system_context_sha256,
                item.user_input_sha256,
                item.request_semantics_sha256,
                "zlib-v1",
                item.response_blob,
                item.response_sha256,
                item.raw_size,
                item.source_count,
                item.created_at,
                item.upstream_id,
                item.provider_model,
                item.orig_upstream_elapsed_ms,
            )

        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                connection.execute("BEGIN IMMEDIATE")
                inserted = 0
                existing = 0
                replaced = 0
                for item in batch:
                    row = _row_tuple(item)
                    if item.replace:
                        connection.execute(_REPLACE, row)
                        replaced += 1
                    else:
                        before_changes = connection.total_changes
                        connection.execute(_INSERT, row)
                        if connection.total_changes > before_changes:
                            inserted += 1
                        else:
                            existing += 1
                connection.commit()
                for _ in range(inserted):
                    self.metrics.write_result("inserted")
                for _ in range(existing):
                    self.metrics.write_result("existing")
                for _ in range(replaced):
                    self.metrics.write_result("replaced")
                return True
            except sqlite3.Error as exc:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                if _is_busy_error(exc) and attempt + 1 < _SQLITE_BUSY_RETRIES:
                    time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
                    continue
                for _ in batch:
                    self.metrics.write_error()
                return False
        return False

    def close(self, *, timeout_seconds: float = 30.0) -> None:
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
                    pass


def canonical_sha256(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


def row_audit_payload(identity: CacheRequestIdentity) -> dict[str, Any]:
    """Small audit projection used by tests and operational diagnostics."""
    return {
        "cache_key_sha256": identity.cache_key.hex(),
        "profile_id": identity.profile.profile_id,
        "canonical_model_id": identity.canonical_model_id,
        "system_context_sha256": identity.system_context_sha256.hex(),
        "user_input_sha256": identity.user_input_sha256.hex(),
        "request_semantics_sha256": identity.request_semantics_sha256.hex(),
        "source_count": identity.source_count,
    }
