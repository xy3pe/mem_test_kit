"""Normalize extraction source UUID markers without rewriting provider payloads."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence
from uuid import UUID


UUID_VALUE = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
PLACEHOLDER_PATTERN = re.compile(r"__MEM2_SOURCE_(\d{6})__")


def canonical_uuid(value: str) -> str:
    """Return the canonical lowercase UUID or raise ValueError."""
    try:
        return str(UUID(value))
    except (AttributeError, ValueError) as exc:
        raise ValueError(f"invalid UUID: {value!r}") from exc


def placeholder_for(index: int) -> str:
    if index <= 0:
        raise ValueError("source placeholder index must be positive")
    return f"__MEM2_SOURCE_{index:06d}__"


@dataclass(frozen=True)
class UUIDMarkerPattern:
    pattern: re.Pattern[str]
    replacement: str

    def __post_init__(self) -> None:
        if "id" not in self.pattern.groupindex:
            raise ValueError("UUID marker pattern must contain a named 'id' group")
        if "{placeholder}" not in self.replacement:
            raise ValueError("UUID marker replacement must contain {placeholder}")


EXTRACT_UUID_MARKER = UUIDMarkerPattern(
    pattern=re.compile(rf"\[ID:\s*(?P<id>{UUID_VALUE})\s*\]"),
    replacement="[ID: {placeholder}]",
)


@dataclass(frozen=True)
class UUIDNormalization:
    canonical_to_placeholder: Mapping[str, str]
    placeholder_to_original: Mapping[str, str]

    @property
    def source_count(self) -> int:
        return len(self.canonical_to_placeholder)

    def placeholder_for_source(self, source_id: str) -> str | None:
        try:
            canonical = canonical_uuid(source_id)
        except ValueError:
            return None
        return self.canonical_to_placeholder.get(canonical)

    def restore_bytes(self, body: bytes) -> bytes:
        restored = body
        for placeholder, original in sorted(
            self.placeholder_to_original.items(), reverse=True
        ):
            restored = restored.replace(
                placeholder.encode("ascii"), original.encode("ascii")
            )
        return restored


def normalize_messages(
    messages: Sequence[Mapping[str, object]],
    *,
    roles: Iterable[str],
    marker_patterns: Sequence[UUIDMarkerPattern] = (EXTRACT_UUID_MARKER,),
) -> tuple[tuple[dict[str, object], ...], UUIDNormalization]:
    """Replace only profile-declared source markers in selected message roles."""
    normalized_roles = frozenset(roles)
    if not normalized_roles:
        raise ValueError("at least one UUID normalization role is required")
    if not marker_patterns:
        raise ValueError("at least one UUID marker pattern is required")

    canonical_to_placeholder: dict[str, str] = {}
    placeholder_to_original: dict[str, str] = {}

    def replace_for(marker: UUIDMarkerPattern):
        def replace_match(match: re.Match[str]) -> str:
            raw = match.group("id")
            canonical = canonical_uuid(raw)
            placeholder = canonical_to_placeholder.get(canonical)
            if placeholder is None:
                placeholder = placeholder_for(len(canonical_to_placeholder) + 1)
                canonical_to_placeholder[canonical] = placeholder
                placeholder_to_original[placeholder] = raw
            return marker.replacement.format(placeholder=placeholder)

        return replace_match

    result: list[dict[str, object]] = []
    for message in messages:
        item = dict(message)
        role = item.get("role")
        content = item.get("content")
        if role in normalized_roles and isinstance(content, str):
            normalized_content = content
            for marker in marker_patterns:
                normalized_content = marker.pattern.sub(
                    replace_for(marker), normalized_content
                )
            item["content"] = normalized_content
        result.append(item)

    normalization = UUIDNormalization(
        canonical_to_placeholder=dict(canonical_to_placeholder),
        placeholder_to_original=dict(placeholder_to_original),
    )
    return tuple(result), normalization


def replace_response_source_ids(
    body: bytes,
    normalization: UUIDNormalization,
) -> bytes:
    """Move a validated response onto the request placeholder namespace."""
    normalized = body
    for canonical, placeholder in normalization.canonical_to_placeholder.items():
        normalized = re.sub(
            re.escape(canonical.encode("ascii")),
            placeholder.encode("ascii"),
            normalized,
            flags=re.IGNORECASE,
        )
    return normalized
