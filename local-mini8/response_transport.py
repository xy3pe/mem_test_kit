"""Worker transports backed by the shared full-response and per-input vector stores."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import random
import sqlite3
import struct
import threading
import time
import urllib.parse
import zlib
from collections import OrderedDict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

import httpx
from evaluation.model_access.common_call import (
    HttpResponse,
    HttpxTransport,
    TransportFailure,
    append_audit,
    audit_path,
    current_model_call_context,
)
from evaluation.model_access.embedding_call import _parse_vectors
from evaluation.model_access.llm_stage import LLMStage, protocol_issue
from gateway.cache_profiles import (
    CacheProfileError,
    CacheResponseInvalid,
    cache_profile,
    canonical_json_bytes,
    prepare_cache_request,
    validate_cache_response,
)
from gateway.response_cache import ResponseCacheStore

MODEL = "DeepSeek-V4.1-Flash-1017"
MAX_OUTPUT = 65536
NO_THINKING = {
    "thinking": {"type": "disabled"},
    "chat_template_kwargs": {"thinking": False, "enable_thinking": False},
}
_VALID_CACHE_MODES = frozenset({"read-write", "read-only", "bypass"})
_LOCK = threading.Lock()
_STORES: dict[Path, ResponseCacheStore] = {}
_INITIALIZED_VECTOR_DBS: set[Path] = set()
_INITIALIZED_ADMISSION_DBS: set[Path] = set()
_KEY_FILE_CACHE: dict[Path, tuple[int, int, tuple[str, ...]]] = {}
_VECTOR_READER_POOL_MAXSIZE = 32
_MAX_VECTOR_READER_POOLS = 16
_VECTOR_READER_POOLS: OrderedDict[
    Path, tuple[tuple[int, int], queue.LifoQueue[sqlite3.Connection]]
] = OrderedDict()
_SQLITE_BUSY_RETRIES = 5
_VECTOR_LOOKUP_CHUNK = 256
_TELEMETRY_SCOPE: ContextVar[dict[str, Any]] = ContextVar(
    "mini8_telemetry_scope", default={}
)


@contextmanager
def telemetry_scope(
    *,
    phase: str | None = None,
    source_id: str | None = None,
    history_id: str | None = None,
    query_id: str | None = None,
    top_k: int | None = None,
) -> Iterator[None]:
    """Attach structured stage/question/cutoff attribution to cache-events.jsonl."""
    merged = dict(_TELEMETRY_SCOPE.get())
    updates = {
        "phase": phase,
        "source_id": source_id,
        "history_id": history_id,
        "query_id": query_id,
        "top_k": top_k,
    }
    for key, value in updates.items():
        if value is not None:
            merged[key] = value
    token = _TELEMETRY_SCOPE.set(merged)
    try:
        yield
    finally:
        _TELEMETRY_SCOPE.reset(token)


def current_telemetry_scope() -> dict[str, Any]:
    return dict(_TELEMETRY_SCOPE.get())


def cache_mode(env_name: str, default: str = "read-write") -> str:
    value = os.getenv(env_name, default).strip().lower() or default
    if value not in _VALID_CACHE_MODES:
        raise ValueError(f"Invalid cache mode {value!r} for {env_name}")
    return value


def cache_dir(*, create: bool = True) -> Path:
    root = Path(os.environ["MINI8_CACHE_DIR"])
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _is_busy_error(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def llm_store(*, read_only: bool = False) -> ResponseCacheStore:
    with _LOCK:
        path = cache_dir(create=not read_only) / "llm-responses.sqlite3"
        key = (path, bool(read_only))
        if key not in _STORES:
            _STORES[key] = ResponseCacheStore(
                path,
                busy_timeout_ms=30000,
                read_only=read_only,
                start_writer=False,
            )
            atexit.register(_STORES[key].close)
        return _STORES[key]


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
        try:
            conn.close()
        except sqlite3.Error:
            pass


def close_vector_readers() -> None:
    with _LOCK:
        pools = [pool for _, pool in _VECTOR_READER_POOLS.values()]
        _VECTOR_READER_POOLS.clear()
    for pool in pools:
        _drain_vector_pool(pool)


atexit.register(close_vector_readers)


@contextmanager
def _borrow_vector_reader(db_path: Path) -> Iterator[sqlite3.Connection]:
    resolved = db_path.resolve()
    file_id = _vector_db_identity(resolved)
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
    for stale in stale_pools:
        _drain_vector_pool(stale)

    conn: sqlite3.Connection | None = None
    if pool is not None:
        try:
            conn = pool.get_nowait()
        except queue.Empty:
            conn = None
    if conn is None:
        conn = sqlite3.connect(
            resolved.as_uri() + "?mode=ro",
            uri=True,
            timeout=30,
            check_same_thread=False,
        )

    broken = False
    try:
        yield conn
    except sqlite3.Error:
        broken = True
        raise
    finally:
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
            try:
                conn.close()
            except sqlite3.Error:
                pass


def init_vectors(*, read_only: bool = False) -> Path | None:
    path = (cache_dir(create=not read_only) / "embedding-vectors.sqlite3").resolve()
    if read_only:
        return path if path.is_file() else None
    with _LOCK:
        if path in _INITIALIZED_VECTOR_DBS and path.is_file():
            return path
        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                with closing(sqlite3.connect(path, timeout=30)) as db:
                    table_exists = (
                        db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vectors'"
                        ).fetchone()
                        is not None
                    )
                    if not table_exists:
                        db.execute("PRAGMA journal_mode=WAL")
                        db.execute(
                            "CREATE TABLE IF NOT EXISTS vectors (key BLOB PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID"
                        )
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
                _INITIALIZED_VECTOR_DBS.add(path)
                return path
            except sqlite3.Error as exc:
                if not _is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
                    raise
                time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
    return path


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
    """Load deduplicated LLM API keys from MINI8_PROVIDER_KEYS_FILE, MINI8_PROVIDER_KEYS, or single key vars."""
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
    if keys_file:
        path = Path(keys_file)
        if path.is_file():
            for token in _read_keys_file_cached(path):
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


def _admission_db_path() -> Path:
    path = (cache_dir() / "provider-admission.sqlite3").resolve()
    with _LOCK:
        if path in _INITIALIZED_ADMISSION_DBS and path.is_file():
            return path
        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                with closing(sqlite3.connect(path, timeout=30)) as db:
                    table_exists = (
                        db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_admission'"
                        ).fetchone()
                        is not None
                    )
                    if not table_exists:
                        db.execute("PRAGMA journal_mode=WAL")
                        db.execute(
                            "CREATE TABLE IF NOT EXISTS provider_admission (provider TEXT PRIMARY KEY,next_send REAL)"
                        )
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
                _INITIALIZED_ADMISSION_DBS.add(path)
                return path
            except sqlite3.Error as exc:
                if not _is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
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


def admission(
    delay: float = 0.0,
    *,
    deadline: float | None = None,
    slot_key: str | None = None,
) -> None:
    """Share one next-send time across the workers, including provider cooldowns."""
    interval = 60 / float(os.getenv("MINI8_LLM_RPM", "45"))
    with closing(sqlite3.connect(_admission_db_path(), timeout=30, isolation_level=None)) as db:
        route = slot_key or os.environ["API_BASE"]
        while True:
            try:
                if not delay:
                    now = time.time()
                    probe = db.execute(
                        "SELECT next_send FROM provider_admission WHERE provider=?",
                        (route,),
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
                next_send = row[0] if row else 0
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
                if db.in_transaction:
                    try:
                        db.rollback()
                    except sqlite3.Error:
                        pass
                if _is_busy_error(exc):
                    time.sleep(_bounded_wait_with_jitter(0.05, deadline))
                    continue
                raise
            time.sleep(_bounded_wait_with_jitter(wait_for, deadline))


def acquire_llm_key_slot(*, deadline: float | None = None) -> tuple[str, str]:
    """Acquire the earliest available key slot across workers; returns ``(api_key, slot_id)``."""
    route = os.environ["API_BASE"]
    keys = load_llm_api_keys()
    if len(keys) <= 1:
        admission(deadline=deadline, slot_key=route)
        return (keys[0] if keys else ""), route

    interval = 60 / float(os.getenv("MINI8_LLM_RPM", "45"))
    slots = [(k, _key_slot_id(route, k)) for k in keys]
    placeholders = ",".join("?" for _ in slots)
    slot_ids = [sid for _, sid in slots]
    with closing(sqlite3.connect(_admission_db_path(), timeout=30, isolation_level=None)) as db:
        while True:
            try:
                now = time.time()
                probe_rows = dict(
                    db.execute(
                        f"SELECT provider, next_send FROM provider_admission WHERE provider IN ({placeholders})",
                        slot_ids,
                    ).fetchall()
                )
                _, _, probe_best_next = min(
                    ((k, sid, float(probe_rows.get(sid, 0.0))) for k, sid in slots),
                    key=lambda item: item[2],
                )
                if probe_best_next > now:
                    time.sleep(_bounded_wait_with_jitter(probe_best_next - now, deadline))
                    continue
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                rows = dict(
                    db.execute(
                        f"SELECT provider, next_send FROM provider_admission WHERE provider IN ({placeholders})",
                        slot_ids,
                    ).fetchall()
                )
                best_key, best_slot, best_next = min(
                    ((k, sid, float(rows.get(sid, 0.0))) for k, sid in slots),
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
                if db.in_transaction:
                    try:
                        db.rollback()
                    except sqlite3.Error:
                        pass
                if _is_busy_error(exc):
                    time.sleep(_bounded_wait_with_jitter(0.05, deadline))
                    continue
                raise
            time.sleep(_bounded_wait_with_jitter(wait_for, deadline))


def metric(row: Mapping[str, Any], *, target_path: Path | None = None) -> None:
    if target_path is not None:
        append_audit(dict(row), target_path)
        return
    path = audit_path()
    if path:
        append_audit(dict(row), path.with_name("cache-events.jsonl"))


def has_reasoning(data: Any) -> bool:
    if not isinstance(data, Mapping):
        return False
    usage = data.get("usage")
    detail = (
        usage.get("completion_tokens_details")
        if isinstance(usage, Mapping)
        else None
    )
    if isinstance(detail, Mapping) and detail.get("reasoning_tokens"):
        return True
    choices = data.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, Mapping):
            continue
        message = choice.get("message")
        if isinstance(message, Mapping) and (
            message.get("reasoning_content") or message.get("reasoning")
        ):
            return True
    return False


def tagged(
    response: HttpResponse,
    status: str,
    *,
    cache_action: str = "default",
    cache_key_sha256: str = "",
) -> HttpResponse:
    headers = {
        **response.headers,
        "X-Mem2-Cache-Status": status,
        "X-Mem2-Cache-Action": cache_action,
    }
    if cache_key_sha256:
        headers["X-Mem2-Cache-Key-Sha256"] = cache_key_sha256
    if isinstance(response, HttpResponse):
        return HttpResponse(
            response.status_code,
            headers,
            response._body,
            json_payload=response._json_payload,
        )
    return HttpResponse(response.status_code, headers, response.body)


def error_response(
    code: str,
    *,
    status_code: int = 422,
    message: str | None = None,
) -> HttpResponse:
    return HttpResponse(
        status_code,
        {},
        json.dumps(
            {
                "error": {
                    "type": "invalid_request_error",
                    "code": code,
                    "message": message or code,
                }
            }
        ).encode(),
    )


def _infer_phase(stage: str, scope: Mapping[str, Any]) -> str:
    explicit = scope.get("phase")
    if stage in ("answer", "judge"):
        return stage
    if stage == "query_rewrite":
        return "retrieval"
    if stage in ("extract", "dedup.single", "dedup.batch", "merge"):
        return "history_build"
    if explicit:
        return str(explicit)
    return "history_build"


def _attach_scope_fields(row: dict[str, Any], stage: str) -> None:
    scope = current_telemetry_scope()
    model_ctx = current_model_call_context()
    row["phase"] = _infer_phase(stage, scope)
    if scope.get("source_id"):
        row["source_id"] = scope["source_id"]
    elif model_ctx.metadata.get("source_id"):
        row["source_id"] = model_ctx.metadata["source_id"]
    if scope.get("history_id"):
        row["history_id"] = scope["history_id"]
    elif model_ctx.metadata.get("history_id"):
        row["history_id"] = model_ctx.metadata["history_id"]
    if scope.get("query_id"):
        row["query_id"] = scope["query_id"]
    elif model_ctx.query_id:
        row["query_id"] = model_ctx.query_id
    if scope.get("top_k") is not None:
        row["top_k"] = int(scope["top_k"])


class LocalTransport:
    def __init__(
        self,
        upstream: Any = None,
        response_check: Callable[[str], str] | None = None,
        *,
        event_log_path: Path | None = None,
        llm_cache_mode: str | None = None,
        embedding_cache_mode: str | None = None,
        embedding_dimensions: int | None = None,
        allow_thinking: bool | None = None,
    ) -> None:
        self.upstream = upstream or _RoutedHttpxTransport()
        self.response_check = response_check
        self.event_log_path = event_log_path
        self._llm_cache_mode = llm_cache_mode
        self._embedding_cache_mode = embedding_cache_mode
        self._embedding_dimensions = embedding_dimensions
        self._allow_thinking = allow_thinking

    def _effective_llm_cache_mode(self) -> str:
        return self._llm_cache_mode or cache_mode("MINI8_LLM_CACHE_MODE", "read-write")

    def _effective_embedding_cache_mode(self) -> str:
        return self._embedding_cache_mode or cache_mode(
            "MINI8_EMBED_CACHE_MODE", "read-write"
        )

    def _effective_embedding_dimensions(self) -> int:
        if self._embedding_dimensions is not None:
            return self._embedding_dimensions
        return int(os.getenv("MINI8_EMBED_DIMENSIONS", "1024"))

    def _effective_allow_thinking(self) -> bool:
        if self._allow_thinking is not None:
            return self._allow_thinking
        return os.getenv("MINI8_ALLOW_THINKING", "false").strip().lower() == "true"

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        stage = headers["X-Mem2-Stage"]
        row: dict[str, Any] = {
            "stage": stage,
            "upstream": 0,
            "lookups": 0,
            "hits": 0,
            "misses": 0,
            "bypass": 0,
            "admission_wait_ms": 0.0,
            "upstream_http_ms": 0.0,
            "status": "error",
            "correlation": headers.get("X-Mem2-Correlation-Id", ""),
        }
        _attach_scope_fields(row, stage)
        started = time.perf_counter()
        try:
            if stage == "embedding":
                response = self.embedding(url, headers, payload, timeout, row)
            else:
                response = self.llm(url, headers, payload, timeout, row)
            row["status"] = response.status_code
            row["cache_status"] = response.header("X-Mem2-Cache-Status", "unknown")
            return response
        finally:
            row["wall_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            metric(row, target_path=self.event_log_path)

    def send(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
        row: dict[str, Any],
    ) -> HttpResponse:
        selected_key = ""
        slot_id: str | None = None
        if row["stage"] != "embedding":
            deadline = time.monotonic() + timeout
            adm_started = time.perf_counter()
            try:
                selected_key, slot_id = acquire_llm_key_slot(deadline=deadline)
            finally:
                row["admission_wait_ms"] = round(
                    float(row.get("admission_wait_ms") or 0.0)
                    + (time.perf_counter() - adm_started) * 1000.0,
                    3,
                )
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TransportFailure(
                    "Shared upstream admission exhausted the attempt time"
                )
        row["upstream"] += 1
        clean = {
            k: v for k, v in headers.items() if k in {"Authorization", "Content-Type"}
        }
        if selected_key and row["stage"] != "embedding":
            clean["Authorization"] = f"Bearer {selected_key}"
        http_started = time.perf_counter()
        try:
            response = self.upstream.post_json(
                url, headers=clean, payload=payload, timeout=timeout
            )
        finally:
            row["upstream_http_ms"] = round(
                float(row.get("upstream_http_ms") or 0.0)
                + (time.perf_counter() - http_started) * 1000.0,
                3,
            )
        if response.status_code == 429 and row["stage"] != "embedding":
            try:
                delay = float(response.header("retry-after", "60"))
            except ValueError:
                delay = 60
            admission(delay=max(2, min(120, delay)), slot_key=slot_id)
        try:
            parsed = response.json()
            usage = parsed.get("usage") if isinstance(parsed, Mapping) else None
            if isinstance(usage, dict):
                row["usage"] = usage
        except ValueError:
            pass
        return response

    def llm(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
        row: dict[str, Any],
    ) -> HttpResponse:
        mode = self._effective_llm_cache_mode()
        profile = str(headers.get("X-Mem2-Cache-Profile") or "").strip()
        cache_action = (
            str(headers.get("X-Mem2-Cache-Action") or "default").strip().lower()
            or "default"
        )
        if cache_action not in {"default", "bypass", "refresh"}:
            row["bypass"] = 1
            return tagged(
                error_response(
                    "invalid_cache_action",
                    status_code=400,
                    message=f"unknown X-Mem2-Cache-Action value {cache_action!r}",
                ),
                "bypass",
                cache_action=cache_action,
            )
        row["cache_action"] = cache_action
        stage = LLMStage(headers["X-Mem2-Stage"])
        if profile and cache_action != "bypass":
            try:
                cache_profile(profile)
            except CacheProfileError as exc:
                row["bypass"] = 1
                return tagged(
                    error_response(
                        "unknown_cache_profile",
                        status_code=400,
                        message=str(exc),
                    ),
                    "bypass",
                    cache_action=cache_action,
                )
        identity = None
        cache_key_sha256 = ""
        raw_model_str = ""
        if profile and cache_action != "bypass" and mode != "bypass":
            try:
                raw_model = payload.get("model") if isinstance(payload, Mapping) else None
                if not isinstance(raw_model, str) or not raw_model.strip():
                    raise CacheProfileError("cacheable request must contain a non-empty string model")
                raw_model_str = raw_model.strip()
                body = canonical_json_bytes(payload)
                cache_ns = os.getenv("MINI8_CACHE_MODEL_ID", "").strip()
                namespace = f"{cache_ns}|{raw_model}" if cache_ns else f"{url}|{raw_model}"
                identity = prepare_cache_request(
                    profile, body, canonical_model_id=namespace
                )
                cache_key_sha256 = identity.cache_key.hex()
                row["cache_key_sha256"] = cache_key_sha256
            except CacheProfileError as exc:
                row["bypass"] = 1
                return tagged(
                    error_response(
                        "invalid_cache_request",
                        status_code=400,
                        message=str(exc),
                    ),
                    "bypass",
                    cache_action=cache_action,
                )
            if cache_action == "default":
                row["lookups"] = 1
                store = llm_store(read_only=(mode == "read-only"))
                cached = store.lookup(
                    identity.cache_key,
                    expected_source_count=identity.source_count,
                    allow_self_heal=(mode == "read-write"),
                )
                if cached is not None:
                    hit = HttpResponse(200, {}, cached.body)
                    try:
                        cached_doc = hit.json()
                    except ValueError:
                        if mode == "read-write":
                            store.evict_corrupt_row(identity.cache_key)
                        cached = None
                        cached_doc = None
                if cached is not None and cached_doc is not None:
                    row["hits"] = 1
                    if not self._effective_allow_thinking() and has_reasoning(cached_doc):
                        row["reasoning_violation"] = True
                        return tagged(
                            error_response("thinking_mode_active"),
                            "hit",
                            cache_action=cache_action,
                            cache_key_sha256=cache_key_sha256,
                        )
                    cached_usage = (
                        cached_doc.get("usage")
                        if isinstance(cached_doc, Mapping)
                        else None
                    ) or {}
                    if isinstance(cached_usage, dict) and cached_usage:
                        row["cached_usage"] = cached_usage
                    row["prompt_length"] = (
                        cached_usage.get("prompt_tokens")
                        if isinstance(cached_usage, Mapping)
                        else None
                    )
                    # New business code must parse the previously recorded response itself.
                    return tagged(
                        hit,
                        "hit",
                        cache_action=cache_action,
                        cache_key_sha256=cache_key_sha256,
                    )
                row["misses"] = 1
            elif mode == "read-only":
                row["bypass"] = 1
            else:
                row["misses"] = 1
        else:
            row["bypass"] = 1
        response = self.send(url, headers, payload, timeout, row)
        usage = row.get("usage")
        row["prompt_length"] = (
            usage.get("prompt_tokens") if isinstance(usage, Mapping) else None
        )
        can_write_refresh = not (cache_action == "refresh" and mode == "read-only")
        status = "miss" if (identity and can_write_refresh) else "bypass"
        doc: Any = None
        if 200 <= response.status_code < 300:
            try:
                doc = response.json()
            except ValueError:
                doc = None
            if not self._effective_allow_thinking() and has_reasoning(doc):
                row["reasoning_violation"] = True
                if identity and mode == "read-write":
                    row["cache_write_rejected"] = "thinking_mode_active"
                return tagged(
                    error_response("thinking_mode_active"),
                    status,
                    cache_action=cache_action,
                    cache_key_sha256=cache_key_sha256,
                )
        if identity and mode == "read-write":
            try:
                validated = validate_cache_response(
                    identity,
                    status_code=response.status_code,
                    body=response.body,
                )
                content = (
                    doc["choices"][0]["message"]["content"]
                    if isinstance(doc, Mapping)
                    else ""
                )
                issue = protocol_issue(stage, content) or (
                    self.response_check(content) if self.response_check else ""
                )
                if issue:
                    row["cache_write_rejected"] = f"protocol_issue:{issue}"
                elif not llm_store().put_sync(
                    identity,
                    validated,
                    replace=(cache_action == "refresh"),
                    upstream_id=url,
                    provider_model=raw_model_str,
                    orig_upstream_elapsed_ms=row.get("upstream_http_ms"),
                ):
                    row["cache_write_rejected"] = "cache_write_dropped"
            except CacheResponseInvalid as exc:
                row["cache_write_rejected"] = exc.reason
        return tagged(
            response,
            status,
            cache_action=cache_action,
            cache_key_sha256=cache_key_sha256,
        )

    def embedding(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
        row: dict[str, Any],
    ) -> HttpResponse:
        raw_input = payload["input"]
        texts = [raw_input] if isinstance(raw_input, str) else list(raw_input)
        dimension = self._effective_embedding_dimensions()
        mode = self._effective_embedding_cache_mode()
        if mode == "bypass":
            row.update(
                lookups=0,
                hits=0,
                misses=0,
                bypass=len(texts),
                input_items=len(texts),
                upstream_items=len(texts),
            )
            response = self.send(
                url, headers, {**payload, "input": texts}, timeout, row
            )
            if response.status_code != 200:
                return tagged(response, "bypass")
            values = _parse_vectors(
                response.json(), expected_count=len(texts), expected_dimension=dimension
            )
            data = [
                {"object": "embedding", "index": i, "embedding": vec}
                for i, vec in enumerate(values)
            ]
            body = {
                "object": "list",
                "model": payload["model"],
                "data": data,
                "usage": row.get("usage", {}),
            }
            return tagged(
                HttpResponse(200, {}, json_payload=body),
                "bypass",
            )

        settings = {k: v for k, v in payload.items() if k != "input"}
        prefix = canonical_json_bytes(
            [url, os.environ["MINI8_EMBED_DIGEST"], dimension, settings]
        )
        keys = [
            hashlib.sha256(prefix + b"\0" + text.encode()).digest() for text in texts
        ]
        by_key = dict(zip(keys, texts))
        vectors: dict[bytes, tuple[float, ...]] = {}
        layout = struct.Struct("<" + str(dimension) + "d")
        read_only = mode == "read-only"
        db_path = init_vectors(read_only=read_only)
        unique_keys = list(by_key.keys())
        corrupt_pairs: list[tuple[bytes, bytes]] = []
        if db_path is not None:
            try:
                with _borrow_vector_reader(db_path) as db:
                    for start in range(0, len(unique_keys), _VECTOR_LOOKUP_CHUNK):
                        chunk = unique_keys[start : start + _VECTOR_LOOKUP_CHUNK]
                        placeholders = ",".join("?" for _ in chunk)
                        for key, raw_blob in db.execute(
                            f"SELECT key, value FROM vectors WHERE key IN ({placeholders})",
                            chunk,
                        ).fetchall():
                            try:
                                vectors[key] = layout.unpack(zlib.decompress(raw_blob))
                            except (struct.error, zlib.error):
                                corrupt_pairs.append((key, raw_blob))
                                row["corrupt_vector_rows"] = (
                                    row.get("corrupt_vector_rows", 0) + 1
                                )
            except sqlite3.OperationalError:
                if not read_only:
                    raise
        if corrupt_pairs and mode == "read-write":
            for attempt in range(_SQLITE_BUSY_RETRIES):
                try:
                    with closing(
                        sqlite3.connect(db_path, timeout=30, isolation_level=None)
                    ) as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.executemany(
                            "DELETE FROM vectors WHERE key=? AND value=?",
                            corrupt_pairs,
                        )
                        db.commit()
                    break
                except sqlite3.Error as exc:
                    if not _is_busy_error(exc) or attempt + 1 >= _SQLITE_BUSY_RETRIES:
                        break
                    time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))

        missing = [key for key in by_key if key not in vectors]
        hit_count = sum(key in vectors for key in keys)
        row.update(
            lookups=len(keys),
            hits=hit_count,
            misses=len(keys) - hit_count,
            input_items=len(keys),
            upstream_items=len(missing),
        )
        status = "hit" if not missing else "miss"
        if missing:
            response = self.send(
                url,
                headers,
                {**payload, "input": [by_key[k] for k in missing]},
                timeout,
                row,
            )
            if response.status_code != 200:
                return tagged(response, status)
            values = _parse_vectors(
                response.json(),
                expected_count=len(missing),
                expected_dimension=dimension,
            )
            for key, vector in zip(missing, values):
                vectors[key] = tuple(vector)
            if mode == "read-write":
                rows_to_write = [
                    (key, zlib.compress(layout.pack(*vector), 1))
                    for key, vector in zip(missing, values)
                ]
                for attempt in range(_SQLITE_BUSY_RETRIES):
                    try:
                        with closing(
                            sqlite3.connect(db_path, timeout=30, isolation_level=None)
                        ) as db:
                            db.execute("BEGIN IMMEDIATE")
                            db.executemany(
                                "INSERT OR IGNORE INTO vectors VALUES (?,?)",
                                rows_to_write,
                            )
                            db.commit()
                        break
                    except sqlite3.Error as exc:
                        if (
                            not _is_busy_error(exc)
                            or attempt + 1 >= _SQLITE_BUSY_RETRIES
                        ):
                            row["vector_write_error"] = str(exc)
                            break
                        time.sleep(0.05 * (2**attempt) + random.uniform(0.0, 0.05))
        data = [
            {"object": "embedding", "index": i, "embedding": list(vectors[key])}
            for i, key in enumerate(keys)
        ]
        body = {
            "object": "list",
            "model": payload["model"],
            "data": data,
            "usage": row.get("usage", {}),
        }
        return tagged(
            HttpResponse(200, {}, json_payload=body),
            status,
        )


class CachedEmbeddingProxy:
    """Loopback OpenAI-compatible /v1/embeddings proxy backed by LocalTransport SQLite vector cache."""

    def __init__(
        self,
        *,
        upstream_base_url: str,
        expected_model: str,
        event_log_path: Path,
        scope_provider: Callable[[], Mapping[str, Any]],
        upstream_transport: Any = None,
        cache_mode_value: str | None = None,
        dimensions: int = 1024,
        timeout_seconds: float = 120.0,
        api_key: str | None = None,
    ) -> None:
        self.upstream_url = upstream_base_url.rstrip("/") + "/embeddings"
        self.expected_model = expected_model
        self.event_log_path = event_log_path
        self.scope_provider = scope_provider
        self.timeout_seconds = timeout_seconds
        self.api_key = (
            api_key.strip()
            if api_key is not None
            else os.getenv("EMBED_API_KEY", "").strip()
        )
        self.transport = LocalTransport(
            upstream=upstream_transport,
            event_log_path=event_log_path,
            embedding_cache_mode=cache_mode_value,
            embedding_dimensions=dimensions,
        )
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("CachedEmbeddingProxy is not started")
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def start(self) -> "CachedEmbeddingProxy":
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                if self.path != "/v1/embeddings":
                    body = json.dumps({"error": "not_found"}).encode()
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                raw_len = self.headers.get("Content-Length")
                try:
                    content_length = int(raw_len) if raw_len is not None else -1
                except ValueError:
                    content_length = -1
                if content_length < 0:
                    body = json.dumps(
                        {"error": "missing_or_invalid_content_length"}
                    ).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                try:
                    payload = json.loads(self.rfile.read(content_length))
                except (ValueError, UnicodeDecodeError):
                    body = json.dumps({"error": "invalid_json"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if not isinstance(payload, dict) or "input" not in payload:
                    body = json.dumps({"error": "invalid_embedding_payload"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if (
                    outer.expected_model
                    and payload.get("model") != outer.expected_model
                ):
                    body = json.dumps(
                        {"error": f"unexpected model: {payload.get('model')}"}
                    ).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                send_dims = os.getenv(
                    "MINI8_EMBED_SEND_DIMENSIONS", "false"
                ).strip().lower() in {"1", "true", "yes", "on"}
                if not send_dims and "dimensions" in payload:
                    payload = {k: v for k, v in payload.items() if k != "dimensions"}
                scope = outer.scope_provider() or {}
                headers = {
                    "X-Mem2-Stage": "embedding",
                    "Content-Type": "application/json",
                }
                if outer.api_key:
                    headers["Authorization"] = f"Bearer {outer.api_key}"
                else:
                    auth = self.headers.get("Authorization")
                    if auth:
                        headers["Authorization"] = auth
                try:
                    with telemetry_scope(
                        phase=scope.get("phase"),
                        source_id=scope.get("source_id"),
                        history_id=scope.get("history_id"),
                        query_id=scope.get("query_id"),
                        top_k=scope.get("top_k"),
                    ):
                        resp = outer.transport.post_json(
                            outer.upstream_url,
                            headers=headers,
                            payload=payload,
                            timeout=outer.timeout_seconds,
                        )
                    code, body = resp.status_code, resp.body
                except Exception as exc:
                    code = 502
                    body = json.dumps(
                        {"error": f"{type(exc).__name__}: {exc}"}
                    ).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self._thread = None

    def __enter__(self) -> "CachedEmbeddingProxy":
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.close()


def is_loopback_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url if "://" in url else f"http://{url}")
    host = (parsed.hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def should_trust_env(url: str) -> bool:
    mode = os.getenv("MINI8_HTTP_TRUST_ENV", "auto").strip().lower() or "auto"
    if mode in {"1", "true", "yes", "on"}:
        return True
    if mode in {"0", "false", "no", "off"}:
        return False
    return not is_loopback_url(url)


_LOOPBACK_CLIENT: httpx.Client | None = None
_REMOTE_CLIENT: httpx.Client | None = None


def _client_for_url(url: str) -> httpx.Client:
    global _LOOPBACK_CLIENT, _REMOTE_CLIENT
    trust = should_trust_env(url)
    with _LOCK:
        if trust:
            if _REMOTE_CLIENT is None:
                _REMOTE_CLIENT = httpx.Client(
                    timeout=90, trust_env=True, follow_redirects=False
                )
                atexit.register(_REMOTE_CLIENT.close)
            return _REMOTE_CLIENT
        if _LOOPBACK_CLIENT is None:
            _LOOPBACK_CLIENT = httpx.Client(
                timeout=90, trust_env=False, follow_redirects=False
            )
            atexit.register(_LOOPBACK_CLIENT.close)
        return _LOOPBACK_CLIENT


def _client() -> httpx.Client:
    return _client_for_url("http://127.0.0.1")


class _RoutedHttpxTransport:
    """Route loopback URLs with trust_env=False and remote URLs with env proxy support."""

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        return HttpxTransport(_client_for_url(url)).post_json(
            url, headers=headers, payload=payload, timeout=timeout
        )
