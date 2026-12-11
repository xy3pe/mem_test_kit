"""SQLite-backed LLM response store, vector cache, key pool, and provider admission DB."""

from __future__ import annotations

import atexit
import hashlib
import os
import queue
import random
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from mem_eval.model_access.common_call import TransportFailure
from mem_eval_gateway.cache import (
    CacheProfileError,
    CacheStoreOptions,
    ResponseCacheStore,
    normalize_logical_model_id,
)

VECTOR_DB_SCHEMA_VERSION = 1
ADMISSION_DB_SCHEMA_VERSION = 1
_VALID_CACHE_MODES = frozenset({"read-write", "read-only", "bypass"})
_BUSY_TIMEOUT_MS = 30000
_SQLITE_BUSY_RETRIES = 5
_VECTOR_READER_POOL_MAXSIZE = 32
_MAX_VECTOR_READER_POOLS = 16

_LOCK = threading.Lock()
_STORES: dict[tuple[Path, bool], ResponseCacheStore] = {}
_INITIALIZED_VECTOR_DBS: set[Path] = set()
_INITIALIZED_ADMISSION_DBS: set[Path] = set()
_KEY_FILE_CACHE: dict[Path, tuple[int, int, tuple[str, ...]]] = {}
_VECTOR_READER_POOLS: OrderedDict[
    Path, tuple[tuple[int, int], queue.LifoQueue[sqlite3.Connection]]
] = OrderedDict()


def cache_mode(env_name: str, default: str = "read-write") -> str:
    """Read and validate a cache mode environment variable."""
    value = os.getenv(env_name, default).strip().lower() or default
    if value not in _VALID_CACHE_MODES:
        raise ValueError(f"Invalid cache mode {value!r} for {env_name}")
    return value


def cache_dir(*, create: bool = True) -> Path:
    """Return the configured ``MINI8_CACHE_DIR``, creating it with 0o700 when writable."""
    root = Path(os.environ["MINI8_CACHE_DIR"])
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def is_busy_error(exc: sqlite3.Error) -> bool:
    """Return True when ``exc`` indicates transient SQLite lock/busy contention."""
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def resolve_llm_cache_namespace(
    raw_model: str,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Return logical LLM cache namespace, preserving explicit legacy URL pins when configured."""
    source = env if env is not None else os.environ
    explicit = str(source.get("MINI8_CACHE_MODEL_ID") or "").strip()
    raw_model_str = str(raw_model or "").strip()
    logical_model = normalize_logical_model_id(raw_model_str, allow_legacy_url_prefix=True)
    if explicit:
        if explicit.lower().startswith(("http://", "https://")):
            if any(ch.isspace() or ord(ch) < 32 for ch in explicit):
                raise CacheProfileError(
                    "MINI8_CACHE_MODEL_ID must not contain whitespace or control chars"
                )
            return f"{explicit}|{raw_model_str}"
        explicit_norm = normalize_logical_model_id(explicit, allow_legacy_url_prefix=True)
        return (
            explicit_norm if explicit_norm == logical_model else f"{explicit_norm}|{logical_model}"
        )
    return logical_model


def llm_store(*, read_only: bool = False) -> ResponseCacheStore:
    """Return a cached ``ResponseCacheStore`` for ``llm-responses.sqlite3``."""
    with _LOCK:
        path = cache_dir(create=not read_only) / "llm-responses.sqlite3"
        key = (path.resolve(), bool(read_only))
        if key not in _STORES:
            options = CacheStoreOptions(
                busy_timeout_ms=_BUSY_TIMEOUT_MS,
                read_only=read_only,
                start_writer=False,
            )
            _STORES[key] = ResponseCacheStore(path, options=options)
            atexit.register(_STORES[key].close)
        return _STORES[key]


def close_llm_stores() -> None:
    """Close and clear all cached ``ResponseCacheStore`` handles."""
    with _LOCK:
        stores = list(_STORES.values())
        _STORES.clear()
    for store in stores:
        store.close()


def _vector_db_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _drain_vector_pool(pool: queue.LifoQueue[sqlite3.Connection]) -> None:
    while True:
        try:
            conn = pool.get_nowait()
        except queue.Empty:
            return
        with suppress(sqlite3.Error):
            conn.close()


def close_vector_readers() -> None:
    """Drain and close all pooled read-only embedding SQLite connections."""
    with _LOCK:
        pools = [pool for _, pool in _VECTOR_READER_POOLS.values()]
        _VECTOR_READER_POOLS.clear()
    for pool in pools:
        _drain_vector_pool(pool)


atexit.register(close_vector_readers)


def _configure_sqlite_pragmas(db: sqlite3.Connection, *, read_only: bool) -> None:
    db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    if not read_only:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")


def _acquire_vector_pool(
    resolved: Path,
    file_id: tuple[int, int] | None,
) -> tuple[queue.LifoQueue[sqlite3.Connection] | None, list[queue.LifoQueue[sqlite3.Connection]]]:
    stale_pools: list[queue.LifoQueue[sqlite3.Connection]] = []
    pool: queue.LifoQueue[sqlite3.Connection] | None = None
    with _LOCK:
        cached = _VECTOR_READER_POOLS.get(resolved)
        if cached is not None:
            cached_id, cached_pool = cached
            if file_id is not None and cached_id == file_id:
                _VECTOR_READER_POOLS.move_to_end(resolved)
                pool = cached_pool
            else:
                _VECTOR_READER_POOLS.pop(resolved, None)
                stale_pools.append(cached_pool)
        if pool is None and file_id is not None:
            pool = queue.LifoQueue(maxsize=_VECTOR_READER_POOL_MAXSIZE)
            _VECTOR_READER_POOLS[resolved] = (file_id, pool)
            while len(_VECTOR_READER_POOLS) > _MAX_VECTOR_READER_POOLS:
                _, (_, evicted_pool) = _VECTOR_READER_POOLS.popitem(last=False)
                stale_pools.append(evicted_pool)
    return pool, stale_pools


def _release_vector_conn(
    resolved: Path,
    file_id: tuple[int, int] | None,
    pool: queue.LifoQueue[sqlite3.Connection] | None,
    conn: sqlite3.Connection,
    *,
    broken: bool,
) -> None:
    returned = False
    if not broken and pool is not None and file_id is not None:
        with _LOCK:
            current = _VECTOR_READER_POOLS.get(resolved)
            if current is not None and current[0] == file_id and current[1] is pool:
                try:
                    pool.put_nowait(conn)
                    returned = True
                except queue.Full:
                    returned = False
    if not returned:
        with suppress(sqlite3.Error):
            conn.close()


@contextmanager
def borrow_vector_reader(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Borrow a pooled read-only SQLite connection for ``embedding-vectors.sqlite3``."""
    resolved = db_path.resolve()
    file_id = _vector_db_identity(resolved)
    pool, stale_pools = _acquire_vector_pool(resolved, file_id)
    for stale in stale_pools:
        _drain_vector_pool(stale)

    conn: sqlite3.Connection | None = None
    if pool is not None:
        with suppress(queue.Empty):
            conn = pool.get_nowait()
    if conn is None:
        conn = sqlite3.connect(
            resolved.as_uri() + "?mode=ro",
            uri=True,
            timeout=_BUSY_TIMEOUT_MS / 1000.0,
            check_same_thread=False,
        )
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")

    broken = False
    try:
        yield conn
    except sqlite3.Error:
        broken = True
        raise
    finally:
        _release_vector_conn(resolved, file_id, pool, conn, broken=broken)


def init_vectors(*, read_only: bool = False) -> Path | None:
    """Ensure ``embedding-vectors.sqlite3`` exists with WAL, busy_timeout, and user_version."""
    path = (cache_dir(create=not read_only) / "embedding-vectors.sqlite3").resolve()
    if read_only:
        return path if path.is_file() else None
    with _LOCK:
        if path in _INITIALIZED_VECTOR_DBS and path.is_file():
            return path
        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                with closing(sqlite3.connect(path, timeout=_BUSY_TIMEOUT_MS / 1000.0)) as db:
                    _configure_sqlite_pragmas(db, read_only=False)
                    table_exists = (
                        db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vectors'"
                        ).fetchone()
                        is not None
                    )
                    if not table_exists:
                        db.execute(
                            "CREATE TABLE IF NOT EXISTS vectors "
                            "(key BLOB PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID"
                        )
                    cur_ver = int(db.execute("PRAGMA user_version").fetchone()[0])
                    if cur_ver < VECTOR_DB_SCHEMA_VERSION:
                        db.execute(f"PRAGMA user_version={VECTOR_DB_SCHEMA_VERSION}")
                with suppress(OSError):
                    path.chmod(0o600)
                _INITIALIZED_VECTOR_DBS.add(path)
                return path
            except sqlite3.Error as exc:
                if not is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
                    raise
                time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
    return path


def delete_corrupt_vectors(db_path: Path, corrupt_pairs: list[tuple[bytes, bytes]]) -> None:
    """Evict confirmed-corrupt vector cache rows using busy-retried write transactions."""
    if not corrupt_pairs:
        return
    for attempt in range(_SQLITE_BUSY_RETRIES):
        try:
            with closing(
                sqlite3.connect(db_path, timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
            ) as db:
                db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
                db.execute("BEGIN IMMEDIATE")
                db.executemany(
                    "DELETE FROM vectors WHERE key=? AND value=?",
                    corrupt_pairs,
                )
                db.commit()
            return
        except sqlite3.Error as exc:
            if not is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
                return
            time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))


def write_vectors(db_path: Path, rows_to_write: list[tuple[bytes, bytes]]) -> str | None:
    """Insert compressed vector cache rows; return an error message on failure else ``None``."""
    if not rows_to_write:
        return None
    for attempt in range(_SQLITE_BUSY_RETRIES):
        try:
            with closing(
                sqlite3.connect(db_path, timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
            ) as db:
                db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
                db.execute("BEGIN IMMEDIATE")
                db.executemany("INSERT OR IGNORE INTO vectors VALUES (?,?)", rows_to_write)
                db.commit()
            return None
        except sqlite3.Error as exc:
            if not is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
                return str(exc)
            time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
    return None


def _read_keys_file_cached(path: Path) -> tuple[str, ...]:
    resolved = path.resolve()
    try:
        st = resolved.stat()
    except OSError:
        return ()
    with _LOCK:
        cached = _KEY_FILE_CACHE.get(resolved)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
    lines: list[str] = []
    seen: set[str] = set()
    for line in resolved.read_text(encoding="utf-8").splitlines():
        token = line.strip()
        if not token or token.startswith("#") or token in seen:
            continue
        seen.add(token)
        lines.append(token)
    result = tuple(lines)
    with _LOCK:
        _KEY_FILE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, result)
    return result


def load_llm_api_keys(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Load deduplicated LLM API keys from keys file, multi-key var, or single key vars."""
    source = env if env is not None else os.environ
    keys: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        token = raw.strip()
        if not token or token.startswith("#") or token in seen:
            return
        seen.add(token)
        keys.append(token)

    keys_file = str(source.get("MINI8_PROVIDER_KEYS_FILE") or "").strip()
    if keys_file and Path(keys_file).is_file():
        for token in _read_keys_file_cached(Path(keys_file)):
            _add(token)

    raw_multi = str(source.get("MINI8_PROVIDER_KEYS") or "").strip()
    if raw_multi:
        for chunk in raw_multi.replace("\n", ",").split(","):
            _add(chunk)

    for var in ("API_KEY", "MINI8_PROVIDER_KEY", "JUDGE_API_KEY"):
        _add(str(source.get(var) or ""))

    return tuple(keys)


def _key_slot_id(route: str, api_key: str) -> str:
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
    return f"{route}|k:{digest}"


def admission_db_path() -> Path:
    """Initialize and return ``provider-admission.sqlite3`` with WAL + user_version."""
    path = (cache_dir() / "provider-admission.sqlite3").resolve()
    with _LOCK:
        if path in _INITIALIZED_ADMISSION_DBS and path.is_file():
            return path
        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                with closing(sqlite3.connect(path, timeout=_BUSY_TIMEOUT_MS / 1000.0)) as db:
                    _configure_sqlite_pragmas(db, read_only=False)
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS provider_admission "
                        "(provider TEXT PRIMARY KEY, next_send REAL)"
                    )
                    cur_ver = int(db.execute("PRAGMA user_version").fetchone()[0])
                    if cur_ver < ADMISSION_DB_SCHEMA_VERSION:
                        db.execute(f"PRAGMA user_version={ADMISSION_DB_SCHEMA_VERSION}")
                with suppress(OSError):
                    path.chmod(0o600)
                _INITIALIZED_ADMISSION_DBS.add(path)
                return path
            except sqlite3.Error as exc:
                if not is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
                    raise
                time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
    return path


def _bounded_wait_with_jitter(wait: float, deadline: float | None) -> float:
    sleep_s = min(max(0.0, wait), 5.0) + random.uniform(0.01, 0.08)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportFailure("Shared upstream admission timed out")
        sleep_s = min(sleep_s, remaining)
    return sleep_s


def _safe_rollback(db: sqlite3.Connection) -> None:
    if db.in_transaction:
        with suppress(sqlite3.Error):
            db.rollback()


def admission(
    delay: float = 0.0,
    *,
    deadline: float | None = None,
    slot_key: str | None = None,
) -> None:
    """Share one next-send time across workers, including per-key provider cooldowns."""
    interval = 60.0 / float(os.getenv("MINI8_LLM_RPM", "45"))
    with closing(
        sqlite3.connect(
            admission_db_path(), timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None
        )
    ) as db:
        db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        route = slot_key or os.environ["API_BASE"]
        while True:
            try:
                if not delay:
                    now = time.time()
                    probe = db.execute(
                        "SELECT next_send FROM provider_admission WHERE provider=?", (route,)
                    ).fetchone()
                    probe_next = probe[0] if probe else 0.0
                    if probe_next > now:
                        time.sleep(_bounded_wait_with_jitter(probe_next - now, deadline))
                        continue
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                row = db.execute(
                    "SELECT next_send FROM provider_admission WHERE provider=?", (route,)
                ).fetchone()
                next_send = row[0] if row else 0.0
                if delay or next_send <= now:
                    db.execute(
                        "INSERT OR REPLACE INTO provider_admission VALUES (?,?)",
                        (route, max(next_send, now + (delay or interval))),
                    )
                    db.commit()
                    return
                db.rollback()
                wait_for = next_send - now
            except sqlite3.Error as exc:
                _safe_rollback(db)
                if is_busy_error(exc):
                    time.sleep(_bounded_wait_with_jitter(0.05, deadline))
                    continue
                raise
            time.sleep(_bounded_wait_with_jitter(wait_for, deadline))


def acquire_llm_key_slot(*, deadline: float | None = None) -> tuple[str, str]:
    """Acquire the earliest available API key slot across workers."""
    route = os.environ["API_BASE"]
    keys = load_llm_api_keys()
    if len(keys) <= 1:
        admission(deadline=deadline, slot_key=route)
        return (keys[0] if keys else ""), route

    interval = 60.0 / float(os.getenv("MINI8_LLM_RPM", "45"))
    slots = [(key, _key_slot_id(route, key)) for key in keys]
    placeholders = ",".join("?" for _ in slots)
    slot_ids = [sid for _, sid in slots]
    select_sql = (
        f"SELECT provider, next_send FROM provider_admission WHERE provider IN ({placeholders})"
    )
    with closing(
        sqlite3.connect(
            admission_db_path(), timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None
        )
    ) as db:
        db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        while True:
            try:
                now = time.time()
                probe_rows = dict(db.execute(select_sql, slot_ids).fetchall())
                _, _, probe_best = min(
                    ((key, sid, float(probe_rows.get(sid, 0.0))) for key, sid in slots),
                    key=lambda item: item[2],
                )
                if probe_best > now:
                    time.sleep(_bounded_wait_with_jitter(probe_best - now, deadline))
                    continue
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                rows = dict(db.execute(select_sql, slot_ids).fetchall())
                best_key, best_slot, best_next = min(
                    ((key, sid, float(rows.get(sid, 0.0))) for key, sid in slots),
                    key=lambda item: item[2],
                )
                if best_next <= now:
                    db.execute(
                        "INSERT OR REPLACE INTO provider_admission VALUES (?,?)",
                        (best_slot, max(best_next, now + interval)),
                    )
                    db.commit()
                    return best_key, best_slot
                db.rollback()
                wait_for = best_next - now
            except sqlite3.Error as exc:
                _safe_rollback(db)
                if is_busy_error(exc):
                    time.sleep(_bounded_wait_with_jitter(0.05, deadline))
                    continue
                raise
            time.sleep(_bounded_wait_with_jitter(wait_for, deadline))


def vector_reader_pool_size() -> int:
    """Return the current number of idle pooled SQLite vector reader connections."""
    with _LOCK:
        return sum(pool.qsize() for _, pool in _VECTOR_READER_POOLS.values())


__all__ = [
    "ADMISSION_DB_SCHEMA_VERSION",
    "VECTOR_DB_SCHEMA_VERSION",
    "acquire_llm_key_slot",
    "admission",
    "admission_db_path",
    "borrow_vector_reader",
    "cache_dir",
    "cache_mode",
    "close_llm_stores",
    "close_vector_readers",
    "delete_corrupt_vectors",
    "init_vectors",
    "is_busy_error",
    "llm_store",
    "load_llm_api_keys",
    "resolve_llm_cache_namespace",
    "vector_reader_pool_size",
    "write_vectors",
]
