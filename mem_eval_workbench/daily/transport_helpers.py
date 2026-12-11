"""HTTP client routing, response tagging, and cached vector lookup helpers."""

from __future__ import annotations

import atexit
import json
import os
import sqlite3
import struct
import threading
import urllib.parse
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from mem_eval.model_access.common_call import HttpResponse, HttpxTransport
from mem_eval_gateway.cache import (
    CacheProfileError,
    cache_profile,
    canonical_json_bytes,
    prepare_cache_request,
)
from mem_eval_workbench.daily.response_cache_db import (
    borrow_vector_reader,
    resolve_llm_cache_namespace,
)

_VECTOR_LOOKUP_CHUNK = 256
_CLIENT_LOCK = threading.Lock()
_LOOPBACK_CLIENT: httpx.Client | None = None
_REMOTE_CLIENT: httpx.Client | None = None


def has_reasoning(data: Any) -> bool:
    """Return True when a chat completion response indicates active thinking/reasoning mode."""
    if not isinstance(data, Mapping):
        return False
    usage = data.get("usage")
    detail = usage.get("completion_tokens_details") if isinstance(usage, Mapping) else None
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
    """Return a copy of ``response`` annotated with Mem Eval cache status headers."""
    headers = {
        **response.headers,
        "X-MemEval-Cache-Status": status,
        "X-MemEval-Cache-Action": cache_action,
    }
    if cache_key_sha256:
        headers["X-MemEval-Cache-Key-Sha256"] = cache_key_sha256
    if isinstance(response, HttpResponse):
        return HttpResponse(
            response.status_code,
            headers,
            response._body,  # pylint: disable=protected-access
            json_payload=response._json_payload,  # pylint: disable=protected-access
        )
    return HttpResponse(response.status_code, headers, response.body)


def error_response(
    code: str,
    *,
    status_code: int = 422,
    message: str | None = None,
) -> HttpResponse:
    """Construct a structured OpenAI-style JSON error ``HttpResponse``."""
    payload = {"error": {"type": "invalid_request_error", "code": code, "message": message or code}}
    return HttpResponse(status_code, {}, json.dumps(payload).encode())


def is_loopback_url(url: str) -> bool:
    """Return True when ``url`` targets a loopback interface."""
    parsed = urllib.parse.urlparse(url if "://" in url else f"http://{url}")
    host = (parsed.hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def should_trust_env(url: str) -> bool:
    """Determine whether HTTP calls to ``url`` should honor system proxy env vars."""
    mode = os.getenv("MINI8_HTTP_TRUST_ENV", "auto").strip().lower() or "auto"
    if mode in {"1", "true", "yes", "on"}:
        return True
    if mode in {"0", "false", "no", "off"}:
        return False
    return not is_loopback_url(url)


def _client_for_url(url: str) -> httpx.Client:
    global _LOOPBACK_CLIENT, _REMOTE_CLIENT  # noqa: PLW0603
    trust = should_trust_env(url)
    with _CLIENT_LOCK:
        if trust:
            if _REMOTE_CLIENT is None:
                _REMOTE_CLIENT = httpx.Client(timeout=90, trust_env=True, follow_redirects=False)
                atexit.register(_REMOTE_CLIENT.close)
            return _REMOTE_CLIENT
        if _LOOPBACK_CLIENT is None:
            _LOOPBACK_CLIENT = httpx.Client(timeout=90, trust_env=False, follow_redirects=False)
            atexit.register(_LOOPBACK_CLIENT.close)
        return _LOOPBACK_CLIENT


class RoutedHttpxTransport:
    """Route loopback URLs with ``trust_env=False`` and remote URLs with env proxy support."""

    @staticmethod
    def post_json(
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        return HttpxTransport(_client_for_url(url)).post_json(
            url, headers=headers, payload=payload, timeout=timeout
        )


def read_cached_vectors(
    db_path: Path | None,
    unique_keys: list[bytes],
    layout: struct.Struct,
    *,
    read_only: bool,
    row: dict[str, Any],
) -> tuple[dict[bytes, tuple[float, ...]], list[tuple[bytes, bytes]]]:
    """Read cached float vectors by SHA-256 key, collecting corrupt blobs for self-heal."""
    vectors: dict[bytes, tuple[float, ...]] = {}
    corrupt_pairs: list[tuple[bytes, bytes]] = []
    if db_path is None:
        return vectors, corrupt_pairs
    try:
        with borrow_vector_reader(db_path) as db:
            for start in range(0, len(unique_keys), _VECTOR_LOOKUP_CHUNK):
                chunk = unique_keys[start : start + _VECTOR_LOOKUP_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"SELECT key, value FROM vectors WHERE key IN ({placeholders})", chunk
                ).fetchall()
                for key, raw_blob in rows:
                    try:
                        vectors[key] = layout.unpack(zlib.decompress(raw_blob))
                    except (struct.error, zlib.error):
                        corrupt_pairs.append((key, raw_blob))
                        row["corrupt_vector_rows"] = row.get("corrupt_vector_rows", 0) + 1
    except sqlite3.OperationalError:
        if not read_only:
            raise
    return vectors, corrupt_pairs


def build_embedding_response(
    model: Any,
    vectors: list[Any],
    usage: Mapping[str, Any],
    status: str,
) -> HttpResponse:
    """Assemble an OpenAI-compatible embedding list response tagged with cache status."""
    data = [
        {"object": "embedding", "index": idx, "embedding": list(vec)}
        for idx, vec in enumerate(vectors)
    ]
    body = {"object": "list", "model": model, "data": data, "usage": dict(usage)}
    return tagged(HttpResponse(200, {}, json_payload=body), status)


def resolve_llm_cache_state(
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    *,
    mode: str,
    row: dict[str, Any],
) -> tuple[Any, str, str, HttpResponse | None]:
    """Validate cache headers and derive the endpoint-agnostic cache identity."""
    profile = str(headers.get("X-MemEval-Cache-Profile") or "").strip()
    cache_action = (
        str(headers.get("X-MemEval-Cache-Action") or "default").strip().lower() or "default"
    )
    if cache_action not in {"default", "bypass", "refresh"}:
        row["bypass"] = 1
        err = tagged(
            error_response(
                "invalid_cache_action",
                status_code=400,
                message=f"unknown X-MemEval-Cache-Action value {cache_action!r}",
            ),
            "bypass",
            cache_action=cache_action,
        )
        return None, cache_action, "", err
    row["cache_action"] = cache_action
    if profile and cache_action != "bypass":
        try:
            cache_profile(profile)
        except CacheProfileError as exc:
            row["bypass"] = 1
            err = tagged(
                error_response("unknown_cache_profile", status_code=400, message=str(exc)),
                "bypass",
                cache_action=cache_action,
            )
            return None, cache_action, "", err
    if not (profile and cache_action != "bypass" and mode != "bypass"):
        row["bypass"] = 1
        return None, cache_action, "", None
    try:
        raw_model = payload.get("model") if isinstance(payload, Mapping) else None
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise CacheProfileError("cacheable request must contain a non-empty string model")
        raw_model_str = raw_model.strip()
        namespace = resolve_llm_cache_namespace(raw_model_str)
        identity = prepare_cache_request(
            profile, canonical_json_bytes(payload), logical_model_id=namespace
        )
        row["cache_key_sha256"] = identity.cache_key.hex()
        return identity, cache_action, raw_model_str, None
    except CacheProfileError as exc:
        row["bypass"] = 1
        err = tagged(
            error_response("invalid_cache_request", status_code=400, message=str(exc)),
            "bypass",
            cache_action=cache_action,
        )
        return None, cache_action, "", err


__all__ = [
    "RoutedHttpxTransport",
    "build_embedding_response",
    "error_response",
    "has_reasoning",
    "is_loopback_url",
    "read_cached_vectors",
    "resolve_llm_cache_state",
    "should_trust_env",
    "tagged",
]
