"""Explicit Gateway cache profiles and canonical request identity."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .uuid_normalization import (
    EXTRACT_UUID_MARKER,
    UUIDMarkerPattern,
    UUIDNormalization,
    UUID_VALUE,
    canonical_uuid,
    normalize_messages,
    replace_response_source_ids,
)


CACHE_KEY_VERSION = 2
CACHE_DB_SCHEMA_VERSION = 1
_DEDUP_DECISIONS = frozenset({"add", "update", "supersede", "noop"})
_RESPONSE_CONTRACTS = frozenset(
    {"chat", "extract", "dedup-single", "dedup-batch"}
)


class CacheProfileError(ValueError):
    pass


class CacheResponseInvalid(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CacheProfile:
    profile_id: str
    normalization_roles: tuple[str, ...]
    normalization_patterns: tuple[UUIDMarkerPattern, ...]
    source_id_fields: tuple[str, ...]
    response_contract: str
    minimum_source_count: int = 0
    candidate_id_pattern: re.Pattern[str] | None = None

    def __post_init__(self) -> None:
        if not self.profile_id:
            raise ValueError("cache profile_id must be non-empty")
        if not self.normalization_roles:
            raise ValueError("cache profile normalization roles must not be empty")
        if self.response_contract not in _RESPONSE_CONTRACTS:
            raise ValueError(
                f"unsupported cache response contract: {self.response_contract!r}"
            )
        if self.minimum_source_count < 0:
            raise ValueError("cache profile minimum_source_count must be non-negative")
        if self.candidate_id_pattern is not None and (
            "id" not in self.candidate_id_pattern.groupindex
        ):
            raise ValueError("candidate ID pattern must contain a named 'id' group")


@dataclass(frozen=True)
class CacheRequestIdentity:
    profile: CacheProfile
    canonical_model_id: str
    canonical_payload: Mapping[str, Any]
    cache_key: bytes
    system_context_sha256: bytes
    user_input_sha256: bytes
    request_semantics_sha256: bytes
    source_count: int
    candidate_ids: frozenset[str]
    normalization: UUIDNormalization


EXACT_CHAT_V1 = CacheProfile(
    profile_id="exact-chat-v1",
    normalization_roles=("user",),
    normalization_patterns=(),
    source_id_fields=(),
    response_contract="chat",
)
EXTRACT_V1 = CacheProfile(
    profile_id="extract-v1",
    normalization_roles=("user",),
    normalization_patterns=(EXTRACT_UUID_MARKER,),
    source_id_fields=("source_id", "source_ids"),
    response_contract="extract",
)
SCHEMA_EXTRACT_V1 = CacheProfile(
    profile_id="schema-extract-v1",
    normalization_roles=("user",),
    normalization_patterns=(
        UUIDMarkerPattern(
            pattern=re.compile(
                rf"(?m)^\[unit_id=(?P<id>{UUID_VALUE})\]$"
            ),
            replacement="[unit_id={placeholder}]",
        ),
    ),
    source_id_fields=("source_unit_ids",),
    response_contract="extract",
    minimum_source_count=1,
)
DEDUP_SINGLE_V1 = CacheProfile(
    profile_id="dedup-single-v1",
    normalization_roles=("user",),
    normalization_patterns=(
        UUIDMarkerPattern(
            pattern=re.compile(
                rf"(?m)^\[Memory ID:\s*(?P<id>{UUID_VALUE})\]\s*$"
            ),
            replacement="[Memory ID: {placeholder}]",
        ),
    ),
    source_id_fields=(),
    response_contract="dedup-single",
    minimum_source_count=1,
)
DEDUP_BATCH_V1 = CacheProfile(
    profile_id="dedup-batch-v1",
    normalization_roles=("user",),
    normalization_patterns=(
        UUIDMarkerPattern(
            pattern=re.compile(rf"(?m)^\[(?P<id>{UUID_VALUE})\](?=:)"),
            replacement="[{placeholder}]",
        ),
        UUIDMarkerPattern(
            pattern=re.compile(rf"(?m)^  e\|(?P<id>{UUID_VALUE})(?=\|)"),
            replacement="  e|{placeholder}",
        ),
    ),
    source_id_fields=("candidate_id",),
    response_contract="dedup-batch",
    minimum_source_count=1,
    candidate_id_pattern=re.compile(
        rf"(?m)^\[(?P<id>{UUID_VALUE})\](?=:)"
    ),
)
CACHE_PROFILES = {
    profile.profile_id: profile
    for profile in (
        EXACT_CHAT_V1,
        EXTRACT_V1,
        SCHEMA_EXTRACT_V1,
        DEDUP_SINGLE_V1,
        DEDUP_BATCH_V1,
    )
}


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
    """Build the only legal cross-run cache identity for an explicit profile."""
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

    candidate_ids = _collect_candidate_ids(
        messages,
        roles=profile.normalization_roles,
        pattern=profile.candidate_id_pattern,
    )

    normalized_messages, normalization = normalize_messages(
        messages,
        roles=profile.normalization_roles,
        marker_patterns=profile.normalization_patterns,
    )
    if normalization.source_count < profile.minimum_source_count:
        raise CacheProfileError(
            f"cache profile {profile.profile_id!r} requires at least "
            f"{profile.minimum_source_count} structural UUID markers"
        )
    normalized_payload = dict(payload)
    normalized_payload["messages"] = list(normalized_messages)
    normalized_payload["model"] = canonical_model_id
    semantics_payload = {
        key: value for key, value in normalized_payload.items() if key != "messages"
    }
    key_payload = {
        "cache_key_version": CACHE_KEY_VERSION,
        "profile_id": profile.profile_id,
        "request": normalized_payload,
    }
    system_messages = [
        item for item in normalized_messages if item.get("role") == "system"
    ]
    non_system_messages = [
        item for item in normalized_messages if item.get("role") != "system"
    ]
    return CacheRequestIdentity(
        profile=profile,
        canonical_model_id=canonical_model_id,
        canonical_payload=normalized_payload,
        cache_key=sha256_bytes(canonical_json_bytes(key_payload)),
        system_context_sha256=sha256_bytes(canonical_json_bytes(system_messages)),
        user_input_sha256=sha256_bytes(canonical_json_bytes(non_system_messages)),
        request_semantics_sha256=sha256_bytes(
            canonical_json_bytes(semantics_payload)
        ),
        source_count=normalization.source_count,
        candidate_ids=candidate_ids,
        normalization=normalization,
    )


def validate_and_normalize_response(
    identity: CacheRequestIdentity,
    *,
    status_code: int,
    body: bytes,
) -> bytes:
    """Return placeholder-normalized response bytes or raise CacheResponseInvalid."""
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
        finish_reason = str(choice.get("finish_reason", "") or "")
        if finish_reason in {"length", "content_filter"}:
            raise CacheResponseInvalid(f"response_finish_reason_{finish_reason}")
        message = choice.get("message")
        if not isinstance(message, Mapping):
            raise CacheResponseInvalid("response_message_missing")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise CacheResponseInvalid("response_content_empty")
        if identity.profile.response_contract == "chat":
            continue
        parsed_content = _first_json_value(content)
        if not isinstance(parsed_content, (dict, list)):
            raise CacheResponseInvalid("response_content_not_json_object_or_array")
        if identity.profile.response_contract == "dedup-single":
            _validate_dedup_single(parsed_content)
            source_ids = []
        elif identity.profile.response_contract == "dedup-batch":
            candidate_ids = _validate_dedup_batch(parsed_content)
            for candidate_id in candidate_ids:
                if candidate_id not in identity.candidate_ids:
                    raise CacheResponseInvalid(
                        "response_candidate_id_unknown"
                    )
            source_ids = []
        else:
            source_ids = _collect_source_ids(
                parsed_content,
                source_id_fields=identity.profile.source_id_fields,
            )
        for source_id in source_ids:
            if identity.normalization.placeholder_for_source(source_id) is None:
                raise CacheResponseInvalid("response_source_id_unknown")
    return replace_response_source_ids(body, identity.normalization)


def restore_cached_response(
    normalized_body: bytes,
    normalization: UUIDNormalization,
) -> bytes:
    return normalization.restore_bytes(normalized_body)


def _validate_dedup_decision(value: object) -> None:
    if not isinstance(value, str) or value not in _DEDUP_DECISIONS:
        raise CacheResponseInvalid("response_dedup_decision_invalid")


def _validate_dedup_single(value: object) -> None:
    if not isinstance(value, Mapping):
        raise CacheResponseInvalid("response_dedup_single_not_object")
    _validate_dedup_decision(value.get("decision"))


def _validate_dedup_batch(value: object) -> list[str]:
    if not isinstance(value, list):
        raise CacheResponseInvalid("response_dedup_batch_not_array")
    if not value:
        raise CacheResponseInvalid("response_dedup_batch_empty")
    candidate_ids: list[str] = []
    seen: set[str] = set()
    for entry in value:
        if not isinstance(entry, Mapping):
            raise CacheResponseInvalid("response_dedup_entry_not_object")
        candidate_id = entry.get("candidate_id")
        if not isinstance(candidate_id, str) or not candidate_id:
            raise CacheResponseInvalid("response_candidate_id_missing")
        try:
            canonical = canonical_uuid(candidate_id)
        except ValueError as exc:
            raise CacheResponseInvalid("response_candidate_id_invalid") from exc
        if candidate_id in seen:
            raise CacheResponseInvalid("response_candidate_id_duplicate")
        seen.add(candidate_id)
        _validate_dedup_decision(entry.get("decision"))
        candidate_ids.append(candidate_id)
    return candidate_ids


def _collect_source_ids(value: Any, *, source_id_fields: tuple[str, ...]) -> list[str]:
    found: list[str] = []

    def collect_field(raw: Any) -> None:
        if isinstance(raw, str):
            found.append(raw)
            return
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, str):
                    raise CacheResponseInvalid("response_source_id_not_string")
                found.append(item)
            return
        if raw is None:
            return
        raise CacheResponseInvalid("response_source_id_not_string")

    def walk(item: Any) -> None:
        if isinstance(item, Mapping):
            for key, child in item.items():
                if key in source_id_fields:
                    collect_field(child)
                else:
                    walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return found


def _first_json_value(text: str) -> object | None:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    decoder = json.JSONDecoder()
    start = 0
    while True:
        positions = [
            position
            for position in (cleaned.find("[", start), cleaned.find("{", start))
            if position >= 0
        ]
        if not positions:
            return None
        start = min(positions)
        try:
            value, _ = decoder.raw_decode(cleaned, start)
            return value
        except json.JSONDecodeError:
            start += 1


def _collect_candidate_ids(
    messages: Sequence[Mapping[str, object]],
    *,
    roles: tuple[str, ...],
    pattern: re.Pattern[str] | None,
) -> frozenset[str]:
    if pattern is None:
        return frozenset()
    normalized_roles = frozenset(roles)
    result: set[str] = set()
    for message in messages:
        if message.get("role") not in normalized_roles:
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        result.update(match.group("id") for match in pattern.finditer(content))
    return frozenset(result)
