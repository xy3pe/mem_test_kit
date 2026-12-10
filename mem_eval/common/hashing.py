"""Canonical SHA-256 hashing, JSON serialization, and endpoint-agnostic cache keys."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

_FILE_CHUNK_BYTES = 1024 * 1024


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    """Stream-hash a file in 1 MiB chunks and return its lowercase hex SHA-256."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(_FILE_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` into deterministic UTF-8 JSON bytes (strict finite numbers)."""
    text = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return text.encode("utf-8")


def canonical_sha256(payload: Any) -> str:
    """Return lowercase hex SHA-256 of canonical JSON encoding for ``payload``."""
    return sha256_bytes(canonical_json_bytes(payload))


def resolve_llm_cache_namespace(
    endpoint_url: str,
    model: str,
    *,
    logical_model_id: str = "",
) -> str:
    """Resolve the LLM response cache namespace decoupling logical model from transport URL.

    When ``logical_model_id`` (e.g. ``MINI8_CACHE_MODEL_ID``) is provided, the cache key
    is bound to ``<logical_model_id>|<model>`` so switching HTTP/HTTPS, host, port, or
    relay preserves existing cache hits. Otherwise falls back to ``<endpoint_url>|<model>``.
    """
    clean_model = str(model or "").strip()
    if not clean_model:
        raise ValueError("model must be a non-empty string")
    logical = str(logical_model_id or "").strip()
    prefix = logical if logical else str(endpoint_url or "").strip()
    if not prefix:
        raise ValueError("either logical_model_id or endpoint_url must be non-empty")
    return f"{prefix}|{clean_model}"
