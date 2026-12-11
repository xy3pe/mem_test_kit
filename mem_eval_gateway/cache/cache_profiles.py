"""Explicit Gateway cache profile (`exact-chat-v1`) and endpoint-agnostic identity."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mem_eval_gateway.shared import canonical_json_bytes as _shared_canonical_json_bytes

from .schema import CACHE_DB_SCHEMA_VERSION

CACHE_KEY_VERSION = 2


class CacheProfileError(ValueError):
    """Raised when a cache profile or request payload cannot produce a legal cache key."""


class CacheResponseInvalid(ValueError):
    """Raised when an upstream response fails strict cacheability validation."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CacheProfile:
    """Allowlisted Gateway response cache profile descriptor."""

    profile_id: str

    def __post_init__(self) -> None:
        if not self.profile_id:
            raise ValueError("cache profile_id must be non-empty")


@dataclass(frozen=True)
class CacheRequestIdentity:
    """Canonical endpoint-agnostic cache identity for one chat completion request."""

    profile: CacheProfile
    canonical_model_id: str
    canonical_payload: Mapping[str, Any]
    cache_key: bytes
    system_context_sha256: bytes
    user_input_sha256: bytes
    request_semantics_sha256: bytes
    source_count: int = 0
    logical_model_id: str = ""
    cache_namespace: str = ""

    def __post_init__(self) -> None:
        if not self.logical_model_id:
            object.__setattr__(self, "logical_model_id", self.canonical_model_id)
        if not self.cache_namespace:
            object.__setattr__(self, "cache_namespace", self.logical_model_id)


EXACT_CHAT_V1 = CacheProfile(profile_id="exact-chat-v1")
CACHE_PROFILES = {EXACT_CHAT_V1.profile_id: EXACT_CHAT_V1}


def cache_profile(profile_id: str) -> CacheProfile:
    """Resolve an allowlisted cache profile or fail closed."""
    try:
        return CACHE_PROFILES[profile_id]
    except KeyError as exc:
        raise CacheProfileError(f"unknown cache profile: {profile_id!r}") from exc


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize JSON canonically, wrapping encoding errors in CacheProfileError."""
    try:
        return _shared_canonical_json_bytes(value)
    except (TypeError, ValueError) as exc:
        raise CacheProfileError(f"request is not canonical JSON: {exc}") from exc


def sha256_bytes(value: bytes) -> bytes:
    """Return raw 32-byte SHA-256 digest."""
    return hashlib.sha256(value).digest()


def normalize_logical_model_id(
    raw_model_id: str,
    *,
    allow_legacy_url_prefix: bool = True,
) -> str:
    """Normalize a logical model namespace and reject physical transport URLs."""
    text = str(raw_model_id or "").strip()
    if not text:
        raise CacheProfileError("canonical model id must be non-empty")
    lowered = text.lower()
    if lowered.startswith(("http://", "https://")):
        if allow_legacy_url_prefix and "|" in text:
            text = text.rsplit("|", 1)[-1].strip()
        else:
            raise CacheProfileError("logical model id must not be a transport URL")
    if not text:
        raise CacheProfileError("canonical model id must be non-empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise CacheProfileError("logical model id must not contain whitespace or control chars")
    if text.lower().startswith(("http://", "https://")):
        raise CacheProfileError("logical model id must not be a transport URL")
    return text


def _resolve_model_namespace(
    *,
    canonical_model_id: str,
    logical_model_id: str | None,
    cache_namespace: str | None,
) -> str:
    if cache_namespace is not None:
        return normalize_logical_model_id(cache_namespace, allow_legacy_url_prefix=False)
    if logical_model_id is not None:
        return normalize_logical_model_id(logical_model_id, allow_legacy_url_prefix=False)
    return normalize_logical_model_id(canonical_model_id, allow_legacy_url_prefix=True)


def prepare_cache_request(
    profile_id: str,
    body: bytes,
    *,
    canonical_model_id: str = "",
    logical_model_id: str | None = None,
    cache_namespace: str | None = None,
) -> CacheRequestIdentity:
    """Build the endpoint-agnostic cross-run cache identity for `exact-chat-v1`."""
    profile = cache_profile(profile_id)
    resolved_model_id = _resolve_model_namespace(
        canonical_model_id=canonical_model_id,
        logical_model_id=logical_model_id,
        cache_namespace=cache_namespace,
    )
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CacheProfileError("cacheable request body must be JSON") from exc
    if not isinstance(payload, dict):
        raise CacheProfileError("cacheable request body must be a JSON object")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise CacheProfileError("cacheable request must contain non-empty messages")
    if any(not isinstance(item, dict) for item in messages):
        raise CacheProfileError("cacheable request messages must be objects")

    canonical_messages = [dict(item) for item in messages]
    canonical_payload = dict(payload)
    canonical_payload["messages"] = canonical_messages
    canonical_payload["model"] = resolved_model_id
    semantics_payload = {
        key: value for key, value in canonical_payload.items() if key != "messages"
    }
    key_payload = {
        "cache_key_version": CACHE_KEY_VERSION,
        "profile_id": profile.profile_id,
        "request": canonical_payload,
    }
    system_messages = [item for item in canonical_messages if item.get("role") == "system"]
    non_system_messages = [item for item in canonical_messages if item.get("role") != "system"]
    return CacheRequestIdentity(
        profile=profile,
        canonical_model_id=resolved_model_id,
        logical_model_id=resolved_model_id,
        cache_namespace=resolved_model_id,
        canonical_payload=canonical_payload,
        cache_key=sha256_bytes(canonical_json_bytes(key_payload)),
        system_context_sha256=sha256_bytes(canonical_json_bytes(system_messages)),
        user_input_sha256=sha256_bytes(canonical_json_bytes(non_system_messages)),
        request_semantics_sha256=sha256_bytes(canonical_json_bytes(semantics_payload)),
        source_count=0,
    )


def validate_cache_response(
    identity: CacheRequestIdentity,
    *,
    status_code: int,
    body: bytes,
) -> bytes:
    """Validate an upstream chat completion response and return bytes untouched."""
    del identity
    if not 200 <= status_code < 300:
        raise CacheResponseInvalid("upstream_status_not_success")
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CacheResponseInvalid("response_body_not_json") from exc
    if not isinstance(payload, Mapping):
        raise CacheResponseInvalid("response_body_not_object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise CacheResponseInvalid("response_choices_missing")
    for choice in choices:
        if not isinstance(choice, Mapping):
            raise CacheResponseInvalid("response_choice_not_object")
        finish_reason = str(choice.get("finish_reason", "") or "").strip().lower()
        if finish_reason in {"length", "content_filter"}:
            raise CacheResponseInvalid(f"response_finish_reason_{finish_reason}")
        message = choice.get("message")
        if not isinstance(message, Mapping):
            raise CacheResponseInvalid("response_message_missing")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise CacheResponseInvalid("response_content_empty")
    return body


__all__ = [
    "CACHE_DB_SCHEMA_VERSION",
    "CACHE_KEY_VERSION",
    "CACHE_PROFILES",
    "EXACT_CHAT_V1",
    "CacheProfile",
    "CacheProfileError",
    "CacheRequestIdentity",
    "CacheResponseInvalid",
    "cache_profile",
    "canonical_json_bytes",
    "normalize_logical_model_id",
    "prepare_cache_request",
    "sha256_bytes",
    "validate_cache_response",
]
