"""Primitive configuration validators and constants for Gateway schemas."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit


class ConfigError(ValueError):
    """Raised when a Gateway configuration or manifest fails strict validation."""


DEFAULT_CACHE_PATH = (
    "/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3"
)
CACHE_MODES = frozenset({"bypass", "read-only", "read-write", "read-write-required"})

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION_ANCHOR_RE = re.compile(
    r"(?:^|[-_.@/])(?:v\d+|\d+(?:\.\d+)+|\d{4,8})(?:$|[-_.@/])",
    re.IGNORECASE,
)


def canonical_model_id_has_version_anchor(canonical_model_id: str) -> bool:
    """Return True if canonical_model_id includes an explicit version or date anchor."""
    text = str(canonical_model_id or "").strip()
    if not text:
        return False
    return _VERSION_ANCHOR_RE.search(text) is not None


def strict_object(
    raw: Any,
    allowed: set[str],
    name: str,
    *,
    optional: set[str] | None = None,
) -> dict[str, Any]:
    """Validate that raw is a JSON object with exact required and optional keys."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} config must be a JSON object")
    opt = optional or set()
    unknown = set(raw) - (allowed | opt)
    missing = allowed - set(raw)
    if unknown:
        raise ConfigError(f"unknown {name} config field: {sorted(unknown)[0]}")
    if missing:
        raise ConfigError(f"missing {name} config field: {sorted(missing)[0]}")
    return raw


def positive_int(value: Any, name: str) -> int:
    """Validate a strictly positive non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return value


def bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    """Validate an integer within [minimum, maximum]."""
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


def nonempty_string(value: Any, name: str) -> str:
    """Validate and strip a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")
    return value.strip()


def nonnegative_float(value: Any, name: str) -> float:
    """Validate a non-negative finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{name} must be a non-negative number")
    return float(value)


def positive_float(value: Any, name: str) -> float:
    """Validate a strictly positive number."""
    parsed = nonnegative_float(value, name)
    if parsed <= 0:
        raise ConfigError(f"{name} must be positive")
    return parsed


def validate_logical_model_id(value: Any, name: str) -> str:
    """Validate an endpoint-agnostic logical model identifier."""
    parsed = nonempty_string(value, name)
    if any(ch.isspace() or ord(ch) < 32 for ch in parsed):
        raise ConfigError(f"{name} must not contain whitespace or control characters")
    if parsed.lower().startswith(("http://", "https://")):
        raise ConfigError(f"{name} must be a logical model id, not a transport URL")
    return parsed


def validate_api_keys(value: Any) -> tuple[str, ...]:
    """Validate a non-empty, duplicate-free API key list."""
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item.strip() for item in value)
    ):
        raise ConfigError("api_keys must be a non-empty string array")
    keys = tuple(item.strip() for item in value)
    if len(keys) != len(set(keys)):
        raise ConfigError("api_keys contains duplicates")
    return keys


def safe_id(value: Any, name: str) -> str:
    """Validate an alphanumeric/dot/underscore/hyphen identifier."""
    parsed = nonempty_string(value, name)
    if not _SAFE_ID.fullmatch(parsed):
        raise ConfigError(f"{name} must contain only letters, digits, '.', '_', or '-'")
    return parsed


def validate_llm_url(value: Any, name: str) -> str:
    """Validate an HTTP(S) chat completions endpoint URL."""
    parsed = nonempty_string(value, name)
    split = urlsplit(parsed)
    if split.scheme not in {"http", "https"} or not split.netloc:
        raise ConfigError(f"{name} must be an http or https URL")
    if not split.path.rstrip("/").endswith("/chat/completions"):
        raise ConfigError(f"{name} must end with /chat/completions")
    if split.fragment or split.query:
        raise ConfigError(f"{name} must not contain query or fragment")
    return parsed.rstrip("/")


def validate_reset_time(value: Any) -> str:
    """Validate an HH:MM 24-hour wall-clock reset time."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        raise ConfigError("quota_reset_time must use HH:MM")
    try:
        hour, minute = (int(part) for part in value.split(":"))
    except ValueError as exc:
        raise ConfigError("quota_reset_time must use HH:MM") from exc
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ConfigError("quota_reset_time must be a valid wall-clock time")
    return value
