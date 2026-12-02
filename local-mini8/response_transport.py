"""Worker transports backed by the shared full-response and per-input vector stores."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import sqlite3
import struct
import threading
import time
import urllib.parse
import zlib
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


def cache_dir() -> Path:
    root = Path(os.environ["MINI8_CACHE_DIR"])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def llm_store() -> ResponseCacheStore:
    with _LOCK:
        path = cache_dir() / "llm-responses.sqlite3"
        if path not in _STORES:
            _STORES[path] = ResponseCacheStore(path)
            atexit.register(_STORES[path].close)
        return _STORES[path]


def init_vectors() -> Path:
    path = cache_dir() / "embedding-vectors.sqlite3"
    with closing(sqlite3.connect(path, timeout=25)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "CREATE TABLE IF NOT EXISTS vectors (key BLOB PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID"
        )
    path.chmod(0o600)
    return path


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
            for line in path.read_text(encoding="utf-8").splitlines():
                _add(line)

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
    path = cache_dir() / "provider-admission.sqlite3"
    if not path.exists():
        with closing(sqlite3.connect(path, timeout=15)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS provider_admission (provider TEXT PRIMARY KEY,next_send REAL)"
            )
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return path


def admission(
    delay: float = 0.0,
    *,
    deadline: float | None = None,
    slot_key: str | None = None,
) -> None:
    """Share one next-send time across the workers, including provider cooldowns."""
    interval = 60 / float(os.getenv("MINI8_LLM_RPM", "45"))
    with closing(sqlite3.connect(_admission_db_path(), timeout=15)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS provider_admission (provider TEXT PRIMARY KEY,next_send REAL)"
        )
        route = slot_key or os.environ["API_BASE"]
        while True:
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
            wait = min(next_send - now, 5.0)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TransportFailure("Shared upstream admission timed out")
                wait = min(wait, remaining)
            time.sleep(wait)


def acquire_llm_key_slot(*, deadline: float | None = None) -> tuple[str, str]:
    """Acquire the earliest available key slot across workers; returns ``(api_key, slot_id)``."""
    route = os.environ["API_BASE"]
    keys = load_llm_api_keys()
    if len(keys) <= 1:
        admission(deadline=deadline, slot_key=route)
        return (keys[0] if keys else ""), route

    interval = 60 / float(os.getenv("MINI8_LLM_RPM", "45"))
    slots = [(k, _key_slot_id(route, k)) for k in keys]
    with closing(sqlite3.connect(_admission_db_path(), timeout=15)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS provider_admission (provider TEXT PRIMARY KEY,next_send REAL)"
        )
        while True:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            placeholders = ",".join("?" for _ in slots)
            rows = dict(
                db.execute(
                    f"SELECT provider, next_send FROM provider_admission WHERE provider IN ({placeholders})",
                    [sid for _, sid in slots],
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
            wait = min(best_next - now, 5.0)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TransportFailure("Shared upstream admission timed out")
                wait = min(wait, remaining)
            time.sleep(wait)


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


def tagged(response: HttpResponse, status: str) -> HttpResponse:
    return HttpResponse(
        response.status_code,
        {**response.headers, "X-Mem2-Cache-Status": status},
        response.body,
    )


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
            selected_key, slot_id = acquire_llm_key_slot(deadline=deadline)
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
        response = self.upstream.post_json(
            url, headers=clean, payload=payload, timeout=timeout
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
        stage = LLMStage(headers["X-Mem2-Stage"])
        if profile:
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
                )
        identity = None
        if profile and mode != "bypass":
            try:
                body = canonical_json_bytes(payload)
                namespace = url + "|" + payload["model"]
                identity = prepare_cache_request(
                    profile, body, canonical_model_id=namespace
                )
            except CacheProfileError as exc:
                row["bypass"] = 1
                return tagged(
                    error_response(
                        "invalid_cache_request",
                        status_code=400,
                        message=str(exc),
                    ),
                    "bypass",
                )
            row["lookups"] = 1
            cached = llm_store().lookup(
                identity.cache_key, expected_source_count=identity.source_count
            )
            if cached is not None:
                hit = HttpResponse(200, {}, cached.body)
                row["hits"] = 1
                cached_doc = hit.json()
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
                return tagged(hit, "hit")
            row["misses"] = 1
        else:
            row["bypass"] = 1
        response = self.send(url, headers, payload, timeout, row)
        usage = row.get("usage")
        row["prompt_length"] = (
            usage.get("prompt_tokens") if isinstance(usage, Mapping) else None
        )
        status = "miss" if identity else "bypass"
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
                return tagged(error_response("thinking_mode_active"), status)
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
                elif not llm_store().enqueue(identity, validated):
                    row["cache_write_rejected"] = "cache_write_dropped"
            except CacheResponseInvalid as exc:
                row["cache_write_rejected"] = exc.reason
        return tagged(response, status)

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
                HttpResponse(200, {}, json.dumps(body, separators=(",", ":")).encode()),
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
        db_path = init_vectors()
        with closing(sqlite3.connect(db_path, timeout=25)) as db:
            for key in by_key:
                found = db.execute(
                    "SELECT value FROM vectors WHERE key=?", (key,)
                ).fetchone()
                if found:
                    try:
                        vectors[key] = layout.unpack(zlib.decompress(found[0]))
                    except (struct.error, zlib.error):
                        with db:
                            db.execute(
                                "DELETE FROM vectors WHERE key=? AND value=?",
                                (key, found[0]),
                            )
                        row["corrupt_vector_rows"] = (
                            row.get("corrupt_vector_rows", 0) + 1
                        )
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
                    with db:
                        for key, vector in zip(missing, values):
                            db.execute(
                                "INSERT OR IGNORE INTO vectors VALUES (?,?)",
                                (key, zlib.compress(layout.pack(*vector), 1)),
                            )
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
            HttpResponse(200, {}, json.dumps(body, separators=(",", ":")).encode()),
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
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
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
