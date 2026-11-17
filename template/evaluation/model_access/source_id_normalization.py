"""Stable source-ID placeholders for extraction model requests."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from uuid import UUID


UUID_VALUE = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_SOURCE_MARKER = re.compile(
    rf"\[ID:\s*(?P<id>{UUID_VALUE})\s*\]",
    re.IGNORECASE,
)


def _canonical_uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (AttributeError, ValueError):
        return ""


def _placeholder(index: int) -> str:
    return f"__MEM2_SOURCE_{index:06d}__"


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


@dataclass(frozen=True)
class SourceIdNormalization:
    original_to_placeholder: Mapping[str, str]
    placeholder_to_original: Mapping[str, str]

    @property
    def source_count(self) -> int:
        return len(self.original_to_placeholder)

    def restore(self, text: str) -> str:
        restored = text
        for placeholder, original in sorted(
            self.placeholder_to_original.items(), reverse=True
        ):
            restored = restored.replace(placeholder, original)
        return restored

    def response_issue(self, text: str) -> str:
        parsed = _first_json_value(text)
        if parsed is None:
            return ""
        if isinstance(parsed, dict):
            if "entities" in parsed:
                items = []
            else:
                items = [parsed]
        elif isinstance(parsed, list):
            items = parsed
        else:
            return "expected_json_object_or_array"
        for item in items:
            if not isinstance(item, Mapping):
                return "item_not_object"
            if "confidence" not in item:
                return "confidence_missing"
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                return "content_empty"
            source_id = item.get("source_id")
            if not isinstance(source_id, str) or not source_id.strip():
                return "source_id_missing"
            raw_confidence = item.get("confidence")
            if isinstance(raw_confidence, bool) or not isinstance(
                raw_confidence, (int, float, str)
            ):
                return "confidence_invalid"
            try:
                confidence = float(raw_confidence)
            except ValueError:
                return "confidence_invalid"
            if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
                return "confidence_invalid"
            evidence = item.get("evidence")
            if evidence is not None and not isinstance(evidence, str):
                return "evidence_invalid"
        for source_id in _collect_source_ids(parsed):
            if source_id in self.placeholder_to_original:
                continue
            canonical = _canonical_uuid(source_id)
            if canonical and canonical in self.original_to_placeholder:
                continue
            return "source_id_not_in_request"
        return ""


def normalize_source_id_messages(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[tuple[dict[str, Any], ...], SourceIdNormalization]:
    """Replace source markers in user messages with stable request-local placeholders."""
    original_to_placeholder: dict[str, str] = {}
    placeholder_to_original: dict[str, str] = {}

    def replace_marker(match: re.Match[str]) -> str:
        original = match.group("id")
        canonical = _canonical_uuid(original)
        if not canonical:
            return match.group(0)
        placeholder = original_to_placeholder.get(canonical)
        if placeholder is None:
            placeholder = _placeholder(len(original_to_placeholder) + 1)
            original_to_placeholder[canonical] = placeholder
            placeholder_to_original[placeholder] = original
        return f"[ID: {placeholder}]"

    normalized: list[dict[str, Any]] = []
    for message in messages:
        item = dict(message)
        content = item.get("content")
        if item.get("role") == "user" and isinstance(content, str):
            item["content"] = _SOURCE_MARKER.sub(replace_marker, content)
        normalized.append(item)
    return tuple(normalized), SourceIdNormalization(
        original_to_placeholder=original_to_placeholder,
        placeholder_to_original=placeholder_to_original,
    )


def _collect_source_ids(value: Any) -> list[str]:
    found: list[str] = []

    def collect(raw: Any) -> None:
        if isinstance(raw, str):
            found.append(raw)
        elif isinstance(raw, list):
            found.extend(str(item) for item in raw if isinstance(item, str))

    def walk(item: Any) -> None:
        if isinstance(item, Mapping):
            for key, child in item.items():
                if key in {"source_id", "source_ids"}:
                    collect(child)
                else:
                    walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return found
