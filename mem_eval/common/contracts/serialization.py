"""Canonical contract serialization and shared structural validators."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import Any

from mem_eval.common.errors import ContractError
from mem_eval.common.hashing import (
    canonical_json_bytes as _raw_canonical_json_bytes,
)
from mem_eval.common.hashing import (
    sha256_bytes,
)

_SHA256_LENGTH = 64
_HEX_CHARS = frozenset("0123456789abcdef")


def _canonical_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ContractError("NaN and infinity are not canonical JSON values")
        return value
    if isinstance(value, Enum):
        return _canonical_value(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _canonical_value(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContractError("canonical JSON object keys must be strings")
            result[key] = _canonical_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_canonical_value(item) for item in value]
        return sorted(items, key=canonical_json_bytes)
    raise ContractError(f"unsupported canonical JSON type: {type(value).__name__}")


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize a contract value (including dataclasses, Enums, sets) as compact UTF-8 JSON."""
    normalized = _canonical_value(value)
    try:
        return _raw_canonical_json_bytes(normalized)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"value is not canonically serializable: {exc}") from exc


def canonical_sha256(value: Any) -> str:
    """Return the lowercase SHA-256 digest of canonical JSON bytes."""
    return sha256_bytes(canonical_json_bytes(value))


def require_text(value: Any, name: str) -> None:
    """Ensure ``value`` is a non-empty, non-whitespace string."""
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be a non-empty string")


def require_optional_text(value: Any, name: str) -> None:
    """Ensure ``value`` is ``None`` or a string."""
    if value is not None and not isinstance(value, str):
        raise ContractError(f"{name} must be a string or None")


def require_sha256(value: Any, name: str) -> None:
    """Ensure ``value`` is a lowercase 64-character hexadecimal SHA-256 digest."""
    if not isinstance(value, str) or len(value) != _SHA256_LENGTH:
        raise ContractError(f"{name} must be a lowercase 64-character SHA-256")
    if value.lower() != value or any(ch not in _HEX_CHARS for ch in value):
        raise ContractError(f"{name} must be a lowercase 64-character SHA-256")


def require_nonnegative_int(value: Any, name: str) -> None:
    """Ensure ``value`` is a non-negative integer (excluding booleans)."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ContractError(f"{name} must be a non-negative integer")


def require_positive_int(value: Any, name: str) -> None:
    """Ensure ``value`` is a positive integer (excluding booleans)."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ContractError(f"{name} must be a positive integer")


def require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    """Ensure ``value`` is a Mapping with string keys."""
    if not isinstance(value, Mapping):
        raise ContractError(f"{name} must be a mapping")
    if any(not isinstance(key, str) for key in value):
        raise ContractError(f"{name} keys must be strings")
    return value


def require_unique_strings(values: tuple[str, ...], name: str) -> None:
    """Ensure ``values`` contains unique non-empty strings."""
    if not isinstance(values, tuple) or any(
        not isinstance(item, str) or not item for item in values
    ):
        raise ContractError(f"{name} must contain non-empty strings")
    if len(values) != len(set(values)):
        raise ContractError(f"{name} must not contain duplicates")


__all__ = [
    "ContractError",
    "canonical_json_bytes",
    "canonical_sha256",
    "require_mapping",
    "require_nonnegative_int",
    "require_optional_text",
    "require_positive_int",
    "require_sha256",
    "require_text",
    "require_unique_strings",
]
