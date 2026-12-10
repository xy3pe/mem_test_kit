"""Shared profile persistence, validators, and env-file resolution helpers."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval_workbench.server.config import (
    DEFAULT_EMBED_ENDPOINT,
    DEFAULT_EMBED_MODEL,
    DEFAULT_LLM_ENDPOINT,
    DEFAULT_LLM_MODEL,
    default_kit_root,
)

PROFILE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Z][A-Z0-9_]*)=(.*)$")
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)")

MODEL_PROFILE_SCHEMA_VERSION = 1
SYSTEM_PROFILE_SCHEMA_VERSION = 1
MAX_PROFILE_HISTORY = 10

FORBIDDEN_SYSTEM_METHOD_KEYS = frozenset(
    {
        "sut_source",
        "sample",
        "endpoint",
        "base_url",
        "api_key",
        "api_key_env",
        "redis_port",
        "es_port",
        "milvus_port",
        "workers",
        "cache",
        "cache_scope",
        "backend_mode",
        "environment",
    }
)

COMPETITOR_FIELDS: dict[str, dict[str, tuple[Any, ...]]] = {
    "resurface": {
        "batch_size": ("写入批大小", 1, 256),
        "embed_max_concurrency": ("向量请求并发数", 1, 256),
        "rerank_enabled": ("启用重排",),
        "stem_english": ("英语词干提取",),
        "neighbour_candidates": ("召回相邻片段",),
    },
    "mnemotree": {
        "batch_size": ("写入批大小", 1, 256),
        "chunk_size": ("分块大小", 1, 65536),
        "chunk_overlap": ("分块重叠长度", 0, 65535),
    },
}


def now_iso() -> str:
    """Return current UTC ISO-8601 timestamp with second precision."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def canonical_sha256(obj: Any) -> str:
    """Return deterministic SHA-256 hex digest of a JSON-serializable structure."""
    payload = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_json_file(path: Path) -> Any:
    """Read UTF-8 JSON content from ``path``."""
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_slug(raw: str, fallback: str) -> str:
    """Normalize a string into a safe lowercase identifier slug."""
    cleaned = _SLUG_RE.sub("_", str(raw or "").strip().lower()).strip("_")
    return (cleaned or fallback)[:64]


def validate_slug_id(raw: Any, label: str = "ID") -> str:
    """Validate an alphanumeric/dot/underscore/hyphen profile identifier."""
    if not isinstance(raw, str) or not PROFILE_ID_RE.fullmatch(raw.strip()):
        raise ValueError(f"无效的 {label}（仅允许字母、数字、点、下划线和连字符，长度 1-64）")
    return raw.strip()


def validate_http_url(raw: Any, label: str, *, allow_empty: bool = False) -> str:
    """Validate an HTTP(S) URL without embedded credentials or shell variables."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if allow_empty:
            return ""
        raise ValueError(f"请填写有效的 {label}")
    if not isinstance(raw, str):
        raise ValueError(f"{label} 必须是字符串")
    val = raw.strip()
    if len(val) > 512 or any(ord(ch) < 32 for ch in val) or "$" in val:
        raise ValueError(f"{label} 包含非法字符")
    parsed = urlsplit(val)
    bad_scheme = parsed.scheme not in {"http", "https"} or not parsed.hostname
    has_creds = bool(parsed.username or parsed.password)
    if bad_scheme or has_creds:
        raise ValueError(f"{label} 必须是无内嵌凭据的 HTTP(S) 地址")
    return val.rstrip("/")


def validate_api_key_env(raw: Any, label: str) -> str:
    """Validate an environment variable name referencing an API credential."""
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{label} 必须是环境变量名字符串")
    val = raw.strip()
    if not val:
        return ""
    if not ENV_VAR_RE.fullmatch(val):
        raise ValueError(f"{label} 必须是合法的大写环境变量名（如 API_KEY、JUDGE_API_KEY）")
    return val


def validate_non_empty_name(raw: Any, label: str, max_len: int = 160) -> str:
    """Validate a single-line non-empty display name."""
    if not isinstance(raw, str):
        raise ValueError(f"{label} 必须是字符串")
    val = raw.strip()
    if not val or len(val) > max_len or any(ord(ch) < 32 for ch in val):
        raise ValueError(f"{label} 不能为空且长度不超过 {max_len}")
    return val


def validate_int_range(raw: Any, label: str, low: int, high: int) -> int:
    """Validate a strict integer within ``[low, high]``."""
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise ValueError(f"{label} 必须是 {low} 至 {high} 之间的整数")
    return raw


def validate_num_range(raw: Any, label: str, low: float, high: float) -> float:
    """Validate a finite number within ``[low, high]``."""
    is_num = not isinstance(raw, bool) and isinstance(raw, (int, float))
    if not is_num or not math.isfinite(float(raw)):
        raise ValueError(f"{label} 必须是有效数值")
    val = float(raw)
    if not low <= val <= high:
        raise ValueError(f"{label} 必须在 {low} 至 {high} 之间")
    return val


def is_loopback_http_url(url: str) -> bool:
    """Return True if ``url`` targets loopback localhost."""
    parsed = urlsplit(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and parsed.hostname in {
        "127.0.0.1",
        "localhost",
        "::1",
    }


def locate_local_env(kit: Path | None = None, bench: Path | None = None) -> Path | None:
    """Locate an optional operator ``local.env`` file without failing if absent."""
    candidates: list[Path] = []
    if bench is not None:
        candidates.append(Path(bench) / "local.env")
    base = Path(kit) if kit is not None else default_kit_root()
    candidates.append(base / "configs" / "local.env")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _strip_quotes(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1]
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    return val


def _expand_env_match(
    match: re.Match[str],
    values: Mapping[str, str],
    lookup: Mapping[str, str],
) -> str:
    name = match.group(1) or match.group(3) or ""
    default_val = match.group(2) or ""
    return values.get(name) or lookup.get(name) or default_val


def parse_local_env_file(
    path: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Parse key=value assignments from a shell env file with simple ${VAR:-def} expansion."""
    values: dict[str, str] = {}
    lookup: dict[str, str] = dict(base_env or {})
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE_RE.match(line)
        if not match:
            continue
        key, val = match.group(1), _strip_quotes(match.group(2))
        resolved = val
        for _ in range(3):
            next_val = _ENV_REF_RE.sub(
                lambda m: _expand_env_match(m, values, lookup),
                resolved,
            ).strip()
            if next_val == resolved:
                break
            resolved = next_val
        values[key] = resolved
        lookup[key] = resolved
    return values


def load_local_env_values(
    *,
    kit: Path | None = None,
    bench: Path | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read key=value settings from local.env if present."""
    env_file = locate_local_env(kit=kit, bench=bench)
    if env_file is None:
        return {}
    return parse_local_env_file(env_file, base_env=base_env or os.environ)


def effective_credential_env(
    *,
    kit: Path | None = None,
    bench: Path | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Merge local.env defaults with process environment overrides."""
    process_env = dict(base_env if base_env is not None else os.environ)
    merged = load_local_env_values(kit=kit, bench=bench, base_env=process_env)
    for key, val in process_env.items():
        if val != "":
            merged[key] = val
    return merged


def resolve_env_placeholder(
    raw: Any,
    fallback: str,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve ``${VAR:-default}`` and ``$VAR`` placeholders against ``env``."""
    if not isinstance(raw, str):
        return str(raw) if raw is not None else fallback
    env_map = env if env is not None else os.environ
    expanded = _ENV_REF_RE.sub(
        lambda m: _expand_env_match(m, {}, env_map),
        raw.strip(),
    ).strip()
    return expanded or fallback


def locate_daily_suite_path(kit: Path | None = None) -> Path:
    """Return the canonical daily suite YAML path."""
    root = Path(kit) if kit is not None else default_kit_root()
    for rel in ("configs/suites/daily_suite.yml", "local-mini8/daily_suite.yml"):
        cand = root / rel
        if cand.is_file():
            return cand
    return root / "configs" / "suites" / "daily_suite.yml"


__all__ = [
    "COMPETITOR_FIELDS",
    "DEFAULT_EMBED_ENDPOINT",
    "DEFAULT_EMBED_MODEL",
    "DEFAULT_LLM_ENDPOINT",
    "DEFAULT_LLM_MODEL",
    "ENV_VAR_RE",
    "FORBIDDEN_SYSTEM_METHOD_KEYS",
    "MAX_PROFILE_HISTORY",
    "MODEL_PROFILE_SCHEMA_VERSION",
    "PROFILE_ID_RE",
    "SYSTEM_PROFILE_SCHEMA_VERSION",
    "atomic_write_json",
    "canonical_sha256",
    "effective_credential_env",
    "file_lock",
    "is_loopback_http_url",
    "load_local_env_values",
    "locate_daily_suite_path",
    "locate_local_env",
    "normalize_slug",
    "now_iso",
    "parse_local_env_file",
    "read_json_file",
    "resolve_env_placeholder",
    "validate_api_key_env",
    "validate_http_url",
    "validate_int_range",
    "validate_non_empty_name",
    "validate_num_range",
    "validate_slug_id",
]
