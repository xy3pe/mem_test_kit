"""Layered configuration loading (CLI > env > local.env > defaults) with fail-fast validation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.errors import ConfigError
from mem_eval.common.repo_url import validate_http_url

_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)=(.*)$")
_SECRET_KEY_TOKENS = ("KEY", "TOKEN", "SECRET", "PASS")
_VALID_CACHE_MODES = frozenset({"read-write", "read-only", "bypass"})
_VALID_BACKEND_MODES = frozenset({"ephemeral-docker", "auto", "colima", "external"})


@dataclass(frozen=True)
class EndpointSettings:
    """Deployment transport settings (excluded from method_fingerprint)."""

    api_base: str
    judge_base_url: str
    embed_base_url: str


@dataclass(frozen=True)
class CacheSettings:
    """Shared SQLite cache runtime policy and endpoint-agnostic logical namespace."""

    cache_dir: Path
    llm_cache_mode: str
    embed_cache_mode: str
    llm_logical_model_id: str


@dataclass(frozen=True)
class RuntimeSettings:
    """Execution concurrency, backend mode, and timebox policy."""

    workers: int
    llm_rpm: float
    backend_mode: str
    daily_deadline_at: str


@dataclass(frozen=True)
class AppSettings:
    """Validated top-level runtime settings with per-field provenance tracking."""

    endpoints: EndpointSettings
    cache: CacheSettings
    runtime: RuntimeSettings
    sources: Mapping[str, str]

    def redacted_summary(self) -> dict[str, Any]:
        """Return a secret-free effective configuration snapshot with field provenance."""
        return {
            "endpoints": {
                "api_base": self.endpoints.api_base,
                "judge_base_url": self.endpoints.judge_base_url,
                "embed_base_url": self.endpoints.embed_base_url,
            },
            "cache": {
                "cache_dir": str(self.cache.cache_dir),
                "llm_cache_mode": self.cache.llm_cache_mode,
                "embed_cache_mode": self.cache.embed_cache_mode,
                "llm_logical_model_id": self.cache.llm_logical_model_id,
            },
            "runtime": {
                "workers": self.runtime.workers,
                "llm_rpm": self.runtime.llm_rpm,
                "backend_mode": self.runtime.backend_mode,
                "daily_deadline_at": self.runtime.daily_deadline_at,
            },
            "sources": dict(self.sources),
        }


def _strip_shell_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
        return val[1:-1]
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    return val


def parse_env_file(path: str | Path) -> dict[str, str]:
    """Parse non-secret key=value assignments from a shell ``local.env`` file."""
    env_path = Path(path)
    if not env_path.is_file():
        return {}
    parsed: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _ENV_LINE_RE.match(line)
        if not match:
            continue
        key, raw_val = match.group(1), match.group(2)
        if any(token in key for token in _SECRET_KEY_TOKENS):
            continue
        val = _strip_shell_value(raw_val)
        if "$" not in val:
            parsed[key] = val
    return parsed


def _pick_value(
    key: str,
    default: str,
    layers: tuple[tuple[str, Mapping[str, Any]], ...],
) -> tuple[str, str]:
    for source_name, mapping in layers:
        raw = mapping.get(key)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip(), source_name
    return default, "default"


def _parse_positive_int(raw: str, key: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if value < 1:
        raise ConfigError(f"{key} must be >= 1, got {value}")
    return value


def _parse_positive_float(raw: str, key: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number, got {raw!r}") from exc
    if value <= 0.0:
        raise ConfigError(f"{key} must be > 0, got {value}")
    return value


def _validate_url_setting(raw: str, key: str) -> str:
    try:
        return validate_http_url(raw, label=key)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def load_app_settings(
    *,
    cli_overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
    defaults: Mapping[str, Any] | None = None,
) -> AppSettings:
    """Load and validate settings in precedence order: CLI > env > env_file > defaults."""
    file_vals = parse_env_file(env_file) if env_file is not None else {}
    layers: tuple[tuple[str, Mapping[str, Any]], ...] = (
        ("cli", cli_overrides or {}),
        ("env", env or {}),
        ("file", file_vals),
        ("default", defaults or {}),
    )
    sources: dict[str, str] = {}

    def get(key: str, fallback: str) -> str:
        val, src = _pick_value(key, fallback, layers)
        sources[key] = src
        return val

    api_base = _validate_url_setting(get("API_BASE", "https://llm.example.invalid/v1"), "API_BASE")
    judge_base = _validate_url_setting(get("JUDGE_BASE_URL", api_base), "JUDGE_BASE_URL")
    embed_base = _validate_url_setting(
        get("EMBED_BASE_URL", "http://127.0.0.1:11434/v1"), "EMBED_BASE_URL"
    )

    llm_mode = get("MINI8_LLM_CACHE_MODE", "read-write")
    embed_mode = get("MINI8_EMBED_CACHE_MODE", "read-write")
    if llm_mode not in _VALID_CACHE_MODES:
        raise ConfigError(f"MINI8_LLM_CACHE_MODE must be one of {sorted(_VALID_CACHE_MODES)}")
    if embed_mode not in _VALID_CACHE_MODES:
        raise ConfigError(f"MINI8_EMBED_CACHE_MODE must be one of {sorted(_VALID_CACHE_MODES)}")

    backend_mode = get("MINI8_BACKEND_MODE", "auto")
    if backend_mode not in _VALID_BACKEND_MODES:
        raise ConfigError(f"MINI8_BACKEND_MODE must be one of {sorted(_VALID_BACKEND_MODES)}")

    deadline = get("DAILY_DEADLINE_AT", "08:00")
    if deadline and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", deadline):
        raise ConfigError(f"DAILY_DEADLINE_AT must be HH:MM or empty, got {deadline!r}")

    return AppSettings(
        endpoints=EndpointSettings(
            api_base=api_base,
            judge_base_url=judge_base,
            embed_base_url=embed_base,
        ),
        cache=CacheSettings(
            cache_dir=Path(get("MINI8_CACHE_DIR", "work/daily-bench/cache")),
            llm_cache_mode=llm_mode,
            embed_cache_mode=embed_mode,
            llm_logical_model_id=get("MINI8_CACHE_MODEL_ID", ""),
        ),
        runtime=RuntimeSettings(
            workers=_parse_positive_int(get("MINI8_WORKERS", "16"), "MINI8_WORKERS"),
            llm_rpm=_parse_positive_float(get("MINI8_LLM_RPM", "45"), "MINI8_LLM_RPM"),
            backend_mode=backend_mode,
            daily_deadline_at=deadline,
        ),
        sources=sources,
    )
