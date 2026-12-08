"""Explicit Gateway cache profile (`exact-chat-v1`) and canonical request identity."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping


CACHE_KEY_VERSION = 2
CACHE_DB_SCHEMA_VERSION = 2


class CacheProfileError(ValueError):
    pass


class CacheResponseInvalid(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CacheProfile:
    profile_id: str

    def __post_init__(self) -> None:
        if not self.profile_id:
            raise ValueError("cache profile_id must be non-empty")


@dataclass(frozen=True)
class CacheRequestIdentity:
    profile: CacheProfile
    canonical_model_id: str
    canonical_payload: Mapping[str, Any]
    cache_key: bytes
    system_context_sha256: bytes
    user_input_sha256: bytes
    request_semantics_sha256: bytes
    # Fixed 0 to preserve CACHE_DB_SCHEMA_VERSION=1 table/row compatibility.
    source_count: int = 0


EXACT_CHAT_V1 = CacheProfile(profile_id="exact-chat-v1")
CACHE_PROFILES = {EXACT_CHAT_V1.profile_id: EXACT_CHAT_V1}


def cache_profile(profile_id: str) -> CacheProfile:
    try:
        return CACHE_PROFILES[profile_id]
    except KeyError as exc:
        raise CacheProfileError(f"unknown cache profile: {profile_id!r}") from exc


def canonical_json_bytes(value: Any) -> bytes:
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise CacheProfileError(f"request is not canonical JSON: {exc}") from exc
    return text.encode("utf-8")


def sha256_bytes(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


def prepare_cache_request(
    profile_id: str,
    body: bytes,
    *,
    canonical_model_id: str,
) -> CacheRequestIdentity:
    """Build the only legal cross-run cache identity for `exact-chat-v1`."""
    profile = cache_profile(profile_id)
    canonical_model_id = canonical_model_id.strip()
    if not canonical_model_id:
        raise CacheProfileError("canonical model id must be non-empty")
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
    canonical_payload["model"] = canonical_model_id
    semantics_payload = {
        key: value for key, value in canonical_payload.items() if key != "messages"
    }
    key_payload = {
        "cache_key_version": CACHE_KEY_VERSION,
        "profile_id": profile.profile_id,
        "request": canonical_payload,
    }
    system_messages = [
        item for item in canonical_messages if item.get("role") == "system"
    ]
    non_system_messages = [
        item for item in canonical_messages if item.get("role") != "system"
    ]
    return CacheRequestIdentity(
        profile=profile,
        canonical_model_id=canonical_model_id,
        canonical_payload=canonical_payload,
        cache_key=sha256_bytes(canonical_json_bytes(key_payload)),
        system_context_sha256=sha256_bytes(canonical_json_bytes(system_messages)),
        user_input_sha256=sha256_bytes(canonical_json_bytes(non_system_messages)),
        request_semantics_sha256=sha256_bytes(
            canonical_json_bytes(semantics_payload)
        ),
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
