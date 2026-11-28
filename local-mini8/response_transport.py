"""Worker transports backed by the shared full-response and per-input vector stores."""
import atexit
import hashlib
import json
import os
import sqlite3
import struct
import threading
import time
import zlib
from contextlib import closing
from pathlib import Path

import httpx
from evaluation.model_access.common_call import HttpResponse, HttpxTransport, TransportFailure, append_audit, audit_path
from evaluation.model_access.embedding_call import _parse_vectors
from evaluation.model_access.llm_stage import LLMStage, protocol_issue
from gateway.cache_profiles import (CacheProfileError, CacheResponseInvalid, canonical_json_bytes,
                                   prepare_cache_request, restore_cached_response, validate_and_normalize_response)
from gateway.response_cache import ResponseCacheStore

MODEL = "DeepSeek-V4.1-Flash-1017"
MAX_OUTPUT = 65536
NO_THINKING = {"thinking": {"type": "disabled"},
               "chat_template_kwargs": {"thinking": False, "enable_thinking": False}}
_LOCK = threading.Lock()
_STORES = {}


def cache_dir():
    root = Path(os.environ["MINI8_CACHE_DIR"])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def llm_store():
    with _LOCK:
        path = cache_dir() / "llm-responses.sqlite3"
        if path not in _STORES:
            _STORES[path] = ResponseCacheStore(path)
            atexit.register(_STORES[path].close)
        return _STORES[path]


def init_vectors():
    path = cache_dir() / "embedding-vectors.sqlite3"
    with closing(sqlite3.connect(path, timeout=25)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS vectors (key BLOB PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID")
    path.chmod(0o600)
    return path


def admission(delay=0.0, *, deadline=None):
    """Share one next-send time across the workers, including provider cooldowns."""
    interval = 60 / float(os.getenv("MINI8_LLM_RPM", "45"))
    with closing(sqlite3.connect(cache_dir() / "llm-responses.sqlite3", timeout=15)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS provider_admission (provider TEXT PRIMARY KEY,next_send REAL)")
        route = os.environ["API_BASE"]
        while True:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute("SELECT next_send FROM provider_admission WHERE provider=?", (route,)).fetchone()
            next_send = row[0] if row else 0
            if delay or next_send <= now:
                db.execute("INSERT OR REPLACE INTO provider_admission VALUES (?,?)",
                           (route, max(next_send, now + (delay or interval))))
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


def metric(row):
    path = audit_path()
    if path:
        append_audit(row, path.with_name("cache-events.jsonl"))


def has_reasoning(data):
    detail = (data.get("usage") or {}).get("completion_tokens_details") or {}
    return bool(detail.get("reasoning_tokens") or any(
        c.get("message", {}).get("reasoning_content") or c.get("message", {}).get("reasoning")
        for c in data.get("choices", [])))


def tagged(response, status):
    return HttpResponse(response.status_code, {**response.headers, "X-Mem2-Cache-Status": status}, response.body)


def error_response(code):
    return HttpResponse(422, {}, json.dumps({"error": {"type": "invalid_request_error", "code": code,
                                                         "message": code}}).encode())


class LocalTransport:
    def __init__(self, upstream=None, response_check=None):
        self.upstream = upstream or HttpxTransport(_client())
        self.response_check = response_check

    def post_json(self, url, *, headers, payload, timeout):
        stage = headers["X-Mem2-Stage"]
        row = {"stage": stage, "upstream": 0, "lookups": 0, "hits": 0, "status": "error",
               "correlation": headers.get("X-Mem2-Correlation-Id", "")}
        try:
            if stage == "embedding":
                response = self.embedding(url, headers, payload, timeout, row)
            else:
                response = self.llm(url, headers, payload, timeout, row)
            row["status"] = response.status_code
            return response
        finally:
            metric(row)

    def send(self, url, headers, payload, timeout, row):
        if row["stage"] != "embedding":
            deadline = time.monotonic() + timeout
            admission(deadline=deadline)
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TransportFailure("Shared upstream admission exhausted the attempt time")
        row["upstream"] += 1
        clean = {k: v for k, v in headers.items() if k in {"Authorization", "Content-Type"}}
        response = self.upstream.post_json(url, headers=clean, payload=payload, timeout=timeout)
        if response.status_code == 429 and row["stage"] != "embedding":
            try:
                delay = float(response.header("retry-after", "60"))
            except ValueError:
                delay = 60
            admission(delay=max(2, min(120, delay)))
        try:
            usage = response.json().get("usage")
            if isinstance(usage, dict):
                row["usage"] = usage
        except ValueError:
            pass
        return response

    def llm(self, url, headers, payload, timeout, row):
        profile = headers.get("X-Mem2-Cache-Profile")
        stage = LLMStage(headers["X-Mem2-Stage"])
        identity = None
        if profile:
            body = canonical_json_bytes(payload)
            namespace = url + "|" + payload["model"]
            try:
                identity = prepare_cache_request(profile, body, canonical_model_id=namespace)
            except CacheProfileError:
                # Prompts without the structural UUID markers can still match byte-for-byte.
                identity = prepare_cache_request("exact-chat-v1", body, canonical_model_id=namespace)
            row["lookups"] = 1
            cached = llm_store().lookup(identity.cache_key, expected_source_count=identity.source_count)
            if cached is not None:
                restored = restore_cached_response(cached.body, identity.normalization)
                hit = HttpResponse(200, {}, restored)
                row["hits"] = 1
                row["prompt_length"] = (hit.json().get("usage") or {}).get("prompt_tokens")
                # New business code must parse the previously recorded response itself.
                return tagged(hit, "hit")
        response = self.send(url, headers, payload, timeout, row)
        row["prompt_length"] = row.get("usage", {}).get("prompt_tokens")
        status = "miss" if identity else "bypass"
        if response.status_code == 200:
            try:
                doc = response.json()
                if has_reasoning(doc):
                    row["reasoning_violation"] = True
                    return tagged(error_response("thinking_mode_active"), status)
                if identity:
                    normalized = validate_and_normalize_response(identity, status_code=200, body=response.body)
                    content = doc["choices"][0]["message"]["content"]
                    if not (protocol_issue(stage, content) or (self.response_check and self.response_check(content))):
                        if not llm_store().enqueue(identity, normalized):
                            raise RuntimeError("SQLite response write queue unavailable")
            except (CacheResponseInvalid, ValueError):
                pass
        return tagged(response, status)

    def embedding(self, url, headers, payload, timeout, row):
        texts = payload["input"]
        dimension = 1024
        settings = {k: v for k, v in payload.items() if k != "input"}
        prefix = canonical_json_bytes([url, os.environ["MINI8_EMBED_DIGEST"], dimension, settings])
        keys = [hashlib.sha256(prefix + b"\0" + text.encode()).digest() for text in texts]
        by_key = dict(zip(keys, texts))
        vectors = {}
        layout = struct.Struct("<" + str(dimension) + "d")
        with closing(sqlite3.connect(cache_dir() / "embedding-vectors.sqlite3", timeout=25)) as db:
            for key in by_key:
                found = db.execute("SELECT value FROM vectors WHERE key=?", (key,)).fetchone()
                if found:
                    try:
                        vectors[key] = layout.unpack(zlib.decompress(found[0]))
                    except (struct.error, zlib.error):
                        with db:
                            db.execute("DELETE FROM vectors WHERE key=? AND value=?", (key, found[0]))
                        row["corrupt_vector_rows"] = row.get("corrupt_vector_rows", 0) + 1
            missing = [key for key in by_key if key not in vectors]
            row.update(lookups=len(keys), hits=sum(key in vectors for key in keys),
                       input_items=len(keys), upstream_items=len(missing))
            status = "hit" if not missing else "miss"
            if missing:
                response = self.send(url, headers, {**payload, "input": [by_key[k] for k in missing]}, timeout, row)
                if response.status_code != 200:
                    return tagged(response, status)
                values = _parse_vectors(response.json(), expected_count=len(missing), expected_dimension=dimension)
                with db:
                    for key, vector in zip(missing, values):
                        vectors[key] = vector
                        db.execute("INSERT OR IGNORE INTO vectors VALUES (?,?)",
                                   (key, zlib.compress(layout.pack(*vector), 1)))
        data = [{"object": "embedding", "index": i, "embedding": vectors[key]} for i, key in enumerate(keys)]
        body = {"object": "list", "model": payload["model"], "data": data, "usage": row.get("usage", {})}
        return tagged(HttpResponse(200, {}, json.dumps(body, separators=(",", ":")).encode()), status)


_CLIENT = None


def _client():
    global _CLIENT
    with _LOCK:
        if _CLIENT is None:
            _CLIENT = httpx.Client(timeout=90, trust_env=False, follow_redirects=False)
            atexit.register(_CLIENT.close)
        return _CLIENT
