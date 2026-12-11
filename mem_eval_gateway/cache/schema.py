"""SQLite schema definition, row codecs, and PRAGMA user_version migrations."""

from __future__ import annotations

import hashlib
import logging
import os
import random
import sqlite3
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

CACHE_DB_SCHEMA_VERSION = 3
SQLITE_BUSY_RETRIES = 5

CACHE_SCHEMA_SQL = """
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
  orig_upstream_elapsed_ms REAL,
  upstream_url TEXT NOT NULL DEFAULT '',
  logical_model_id TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS llm_responses_prompt_input
  ON llm_responses(profile_id, system_context_sha256, user_input_sha256);
"""

V2_PROVENANCE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("upstream_id", "TEXT NOT NULL DEFAULT ''"),
    ("provider_model", "TEXT NOT NULL DEFAULT ''"),
    ("orig_upstream_elapsed_ms", "REAL"),
)

V3_PROVENANCE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("upstream_url", "TEXT NOT NULL DEFAULT ''"),
    ("logical_model_id", "TEXT NOT NULL DEFAULT ''"),
)

ALL_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    *V2_PROVENANCE_COLUMNS,
    *V3_PROVENANCE_COLUMNS,
)

INSERT_RESPONSE_SQL = """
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
  orig_upstream_elapsed_ms,
  upstream_url,
  logical_model_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

REPLACE_RESPONSE_SQL = """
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
  orig_upstream_elapsed_ms,
  upstream_url,
  logical_model_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

SELECT_V3_SQL = """
SELECT response_codec, response_blob, response_sha256, raw_size,
       source_count, created_at, upstream_id, provider_model,
       orig_upstream_elapsed_ms, upstream_url, logical_model_id
FROM llm_responses
WHERE cache_key = ?
"""

SELECT_V2_SQL = """
SELECT response_codec, response_blob, response_sha256, raw_size,
       source_count, created_at, upstream_id, provider_model,
       orig_upstream_elapsed_ms
FROM llm_responses
WHERE cache_key = ?
"""

SELECT_V1_SQL = """
SELECT response_codec, response_blob, response_sha256, raw_size,
       source_count, created_at
FROM llm_responses
WHERE cache_key = ?
"""


class CorruptCacheRowError(ValueError):
    """Raised when a cached row's stored payload fails integrity checks."""


@dataclass(frozen=True)
class CacheSchemaState:
    """Detected schema capabilities of an opened cache database."""

    missing_readonly_db: bool = False
    has_v2_provenance: bool = True
    has_v3_provenance: bool = True


@dataclass(frozen=True)
class CacheStoreOptions:
    """Configuration options for ResponseCacheStore."""

    reader_connections: int = 2
    writer_queue_size: int = 2048
    zlib_level: int = 3
    busy_timeout_ms: int = 30000
    write_wait_seconds: float = 5.0
    read_only: bool = False
    allow_self_heal: bool = True
    start_writer: bool = True

    def validate(self) -> None:
        """Validate numeric ranges fail-closed."""
        if not 1 <= int(self.reader_connections) <= 32:
            raise ValueError("reader_connections must be between 1 and 32")
        if int(self.writer_queue_size) <= 0:
            raise ValueError("writer_queue_size must be positive")
        if not 0 <= int(self.zlib_level) <= 9:
            raise ValueError("zlib_level must be between 0 and 9")
        if int(self.busy_timeout_ms) <= 0:
            raise ValueError("busy_timeout_ms must be positive")
        if float(self.write_wait_seconds) < 0:
            raise ValueError("write_wait_seconds must be non-negative")


@dataclass(frozen=True)
class CacheWriteMetadata:
    """Provenance and write-mode metadata stored alongside a cached response."""

    replace: bool = False
    upstream_id: str = ""
    provider_model: str = ""
    upstream_url: str = ""
    orig_upstream_elapsed_ms: float | None = None


@dataclass(frozen=True)
class CachedResponse:
    """Validated cached response body plus provenance metadata."""

    body: bytes
    source_count: int
    created_at: int = 0
    upstream_id: str = ""
    provider_model: str = ""
    orig_upstream_elapsed_ms: float | None = None
    upstream_url: str = ""
    logical_model_id: str = ""


@dataclass(frozen=True)
class CacheWriteItem:
    """Prepared compressed row ready for SQLite persistence."""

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
    upstream_url: str = ""
    logical_model_id: str = ""
    replace: bool = False


def canonical_sha256(value: bytes) -> bytes:
    """Return raw SHA-256 digest of bytes."""
    return hashlib.sha256(value).digest()


def encode_row_tuple(item: CacheWriteItem) -> tuple[Any, ...]:
    """Serialize one CacheWriteItem into SQLite parameter order."""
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
        item.upstream_url,
        item.logical_model_id,
    )


def decode_cache_row(
    row: tuple[Any, ...],
    *,
    expected_source_count: int | None,
) -> CachedResponse:
    """Decompress and integrity-check a fetched SQLite row."""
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
        upstream_url,
        logical_model_id,
    ) = row
    if codec != "zlib-v1":
        raise ValueError(f"unsupported response codec: {codec!r}")
    body = zlib.decompress(blob)
    if len(body) != int(expected_size):
        raise CorruptCacheRowError("cached response size mismatch")
    if canonical_sha256(body) != bytes(expected_sha256):
        raise CorruptCacheRowError("cached response hash mismatch")
    if expected_source_count is not None and int(source_count) != int(expected_source_count):
        raise ValueError("cached response source count mismatch")
    return CachedResponse(
        body=body,
        source_count=int(source_count),
        created_at=int(created_at or 0),
        upstream_id=str(upstream_id or ""),
        provider_model=str(provider_model or ""),
        orig_upstream_elapsed_ms=(
            float(orig_upstream_elapsed_ms) if orig_upstream_elapsed_ms is not None else None
        ),
        upstream_url=str(upstream_url or ""),
        logical_model_id=str(logical_model_id or ""),
    )


def is_sqlite_busy_error(exc: sqlite3.Error) -> bool:
    """Return True if a SQLite error indicates lock contention."""
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def open_cache_connection(
    path: Path,
    *,
    busy_timeout_seconds: float,
    read_only: bool,
) -> sqlite3.Connection:
    """Open a SQLite cache connection with explicit busy_timeout and optional read-only mode."""
    uri = f"{path.as_uri()}?mode=ro" if read_only else path.as_uri()
    connection = sqlite3.connect(
        uri,
        uri=True,
        timeout=busy_timeout_seconds,
        isolation_level=None,
        check_same_thread=False,
    )
    try:
        connection.execute(f"PRAGMA busy_timeout={int(busy_timeout_seconds * 1000)}")
        if read_only:
            connection.execute("PRAGMA query_only=ON")
    except Exception:
        connection.close()
        raise
    return connection


def _table_exists(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_responses'"
    ).fetchone()
    return row is not None


def _table_columns(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[1]) for row in connection.execute("PRAGMA table_info(llm_responses)").fetchall()
    }


def _schema_state_from_columns(cols: set[str]) -> CacheSchemaState:
    return CacheSchemaState(
        missing_readonly_db=False,
        has_v2_provenance=all(name in cols for name, _ in V2_PROVENANCE_COLUMNS),
        has_v3_provenance=all(name in cols for name, _ in V3_PROVENANCE_COLUMNS),
    )


def _inspect_readonly_database(path: Path, busy_timeout_seconds: float) -> CacheSchemaState:
    if not path.is_file():
        return CacheSchemaState(missing_readonly_db=True)
    connection = open_cache_connection(
        path,
        busy_timeout_seconds=busy_timeout_seconds,
        read_only=True,
    )
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version not in {0, 1, 2, CACHE_DB_SCHEMA_VERSION}:
            raise RuntimeError(f"unsupported response cache schema version: {version}")
        if not _table_exists(connection):
            return CacheSchemaState(missing_readonly_db=True)
        return _schema_state_from_columns(_table_columns(connection))
    finally:
        connection.close()


def _migrate_existing_schema(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("BEGIN IMMEDIATE")
    try:
        cols = _table_columns(connection)
        for col_name, col_def in ALL_MIGRATION_COLUMNS:
            if col_name not in cols:
                connection.execute(f"ALTER TABLE llm_responses ADD COLUMN {col_name} {col_def}")
        connection.execute(f"PRAGMA user_version={CACHE_DB_SCHEMA_VERSION}")
        connection.commit()
    except Exception:
        try:
            connection.rollback()
        except sqlite3.Error as rollback_exc:
            LOGGER.debug("SQLite rollback failed during migration: %s", rollback_exc)
        raise


def _apply_writable_schema(connection: sqlite3.Connection) -> CacheSchemaState:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version not in {0, 1, 2, CACHE_DB_SCHEMA_VERSION}:
        raise RuntimeError(f"unsupported response cache schema version: {version}")
    if not _table_exists(connection):
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.executescript(CACHE_SCHEMA_SQL)
        connection.execute(f"PRAGMA user_version={CACHE_DB_SCHEMA_VERSION}")
        return _schema_state_from_columns(_table_columns(connection))
    cols = _table_columns(connection)
    missing_columns = any(col_name not in cols for col_name, _ in ALL_MIGRATION_COLUMNS)
    if version < CACHE_DB_SCHEMA_VERSION or missing_columns:
        _migrate_existing_schema(connection)
    else:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
    return _schema_state_from_columns(_table_columns(connection))


def initialize_cache_schema(
    path: Path,
    *,
    busy_timeout_seconds: float,
    read_only: bool,
) -> CacheSchemaState:
    """Initialize or migrate the SQLite cache schema with WAL and PRAGMA user_version."""
    if read_only:
        return _inspect_readonly_database(path, busy_timeout_seconds)

    last_error: sqlite3.Error | None = None
    schema_state: CacheSchemaState | None = None
    for attempt in range(SQLITE_BUSY_RETRIES):
        connection = open_cache_connection(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            read_only=False,
        )
        try:
            schema_state = _apply_writable_schema(connection)
            break
        except sqlite3.Error as exc:
            last_error = exc
            if not is_sqlite_busy_error(exc) or attempt + 1 >= SQLITE_BUSY_RETRIES:
                raise
            time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
        finally:
            connection.close()
    else:
        if last_error is not None:
            raise last_error
    try:
        os.chmod(path, 0o600)
    except FileNotFoundError:
        LOGGER.debug("Cache database file disappeared before chmod: %s", path)
    if schema_state is None:
        raise RuntimeError("cache schema initialization did not inspect schema state")
    return schema_state
