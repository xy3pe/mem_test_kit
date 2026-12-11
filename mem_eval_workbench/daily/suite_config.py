"""Declarative configuration loader for daily multi-subject evaluations."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.errors import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SUITE_CONFIG = REPO_ROOT / "configs" / "suites" / "daily_suite.yml"
VALID_SUBJECT_TYPES = frozenset({"agent_memory", "competitor"})
VALID_CACHE_MODES = frozenset({"read-write", "read-only", "bypass"})
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
_SLUG_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


class SuiteConfigError(ConfigError, ValueError):
    """Raised when the daily suite configuration is invalid."""


def expand_env(value: Any, env: Mapping[str, str]) -> Any:
    """Recursively expand ``${VAR}`` and ``${VAR:-default}`` placeholders."""
    if isinstance(value, str):

        def _replace(match: re.Match[str]) -> str:
            key, default = match.group(1), match.group(2)
            found = env.get(key)
            if found is not None and found != "":
                return found
            return default if default is not None else ""

        return _ENV_PATTERN.sub(_replace, value)
    if isinstance(value, list):
        return [expand_env(item, env) for item in value]
    if isinstance(value, dict):
        return {k: expand_env(v, env) for k, v in value.items()}
    return value


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SuiteConfigError(f"{field_name} must be a non-empty string")
    return value.strip()


def _require_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SuiteConfigError(f"{field_name} must be a positive integer")
    return value


def _require_positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise SuiteConfigError(f"{field_name} must be a positive number")
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError as exc:
            raise SuiteConfigError(f"{field_name} must be a positive number") from exc
    if not isinstance(value, (int, float)) or float(value) <= 0:
        raise SuiteConfigError(f"{field_name} must be a positive number")
    return float(value)


def _resolve_workers(value: Any, field_name: str) -> int:
    if isinstance(value, str) and value.strip().lower() == "auto":
        cpus = os.cpu_count() or 8
        return min(32, max(8, cpus * 2))
    return _require_positive_int(value, field_name)


def _require_slug(value: Any, field_name: str) -> str:
    text = _require_non_empty_str(value, field_name)
    if not _SLUG_PATTERN.match(text):
        raise SuiteConfigError(f"{field_name} must match [a-zA-Z0-9._-]: {text!r}")
    return text


def parse_cutoffs(raw: Any, field_name: str = "cutoffs") -> tuple[int, ...]:
    """Parse and deduplicate positive integer retrieval cutoffs."""
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        values = [_require_positive_int(part, field_name) for part in parts]
    elif isinstance(raw, (list, tuple)):
        values = [_require_positive_int(item, field_name) for item in raw]
    else:
        raise SuiteConfigError(f"{field_name} must be a list of positive integers")
    if not values:
        raise SuiteConfigError(f"{field_name} must not be empty")
    return tuple(sorted(set(values)))


@dataclass(frozen=True)
class LLMSettings:
    """Validated LLM runtime and sampling settings for a suite target."""

    model: str
    endpoint: str
    max_tokens: int = 65536
    thinking_enabled: bool = False
    reasoning_effort: str = ""
    temperature: float = 0.0
    max_attempts: int = 2
    attempt_timeout_seconds: float = 120.0
    deadline_seconds: float = 245.0
    qa_timeout_seconds: float = 180.0
    rpm: float = 45.0

    def __post_init__(self) -> None:
        _require_non_empty_str(self.model, "llm.model")
        _require_non_empty_str(self.endpoint, "llm.endpoint")
        _require_positive_int(self.max_tokens, "llm.max_tokens")
        if not isinstance(self.thinking_enabled, bool):
            raise SuiteConfigError("llm.thinking_enabled must be boolean")
        if not isinstance(self.reasoning_effort, str):
            raise SuiteConfigError("llm.reasoning_effort must be a string")
        if isinstance(self.temperature, bool) or not isinstance(self.temperature, (int, float)):
            raise SuiteConfigError("llm.temperature must be numeric")
        _require_positive_int(self.max_attempts, "llm.max_attempts")
        _require_positive_float(self.attempt_timeout_seconds, "llm.attempt_timeout_seconds")
        _require_positive_float(self.deadline_seconds, "llm.deadline_seconds")
        _require_positive_float(self.qa_timeout_seconds, "llm.qa_timeout_seconds")
        _require_positive_float(self.rpm, "llm.rpm")


@dataclass(frozen=True)
class EmbeddingSettings:
    """Validated embedding model settings for a suite target."""

    model: str
    endpoint: str
    dimensions: int = 1024
    max_attempts: int = 2
    attempt_timeout_seconds: float = 120.0
    deadline_seconds: float = 245.0

    def __post_init__(self) -> None:
        _require_non_empty_str(self.model, "embedding.model")
        _require_non_empty_str(self.endpoint, "embedding.endpoint")
        _require_positive_int(self.dimensions, "embedding.dimensions")
        _require_positive_int(self.max_attempts, "embedding.max_attempts")
        _require_positive_float(self.attempt_timeout_seconds, "embedding.attempt_timeout_seconds")
        _require_positive_float(self.deadline_seconds, "embedding.deadline_seconds")


@dataclass(frozen=True)
class CachePolicy:
    """Validated LLM and embedding cache mode settings."""

    llm_cache_mode: str = "read-write"
    embedding_cache_mode: str = "read-write"
    shared_llm_cache: bool = True
    shared_embedding_cache: bool = True

    def __post_init__(self) -> None:
        if self.llm_cache_mode not in VALID_CACHE_MODES:
            raise SuiteConfigError(f"invalid llm_cache_mode: {self.llm_cache_mode}")
        if self.embedding_cache_mode not in VALID_CACHE_MODES:
            raise SuiteConfigError(f"invalid embedding_cache_mode: {self.embedding_cache_mode}")


@dataclass(frozen=True)
class RunSpecContext:
    """Provenance and identity fields attached when serializing ``run-spec.json``."""

    run_id: str = ""
    kit_commit: str = ""
    subject_commit: str = ""
    method_fingerprint: str = ""
    deployment_id: str = ""
    selection_digest: str = ""
    selection_key: str = ""
    cache_dir: str = ""
    embedding_digest: str = ""


@dataclass(frozen=True)
class TargetConfig:
    """Declarative specification for one daily evaluation target."""

    id: str
    enabled: bool
    subject_id: str
    subject_name: str
    subject_type: str
    repository: str
    config_group: str
    description: str
    sampling_config: Path
    longmemeval_granularity: str
    cutoffs: tuple[int, ...]
    primary_cutoff: int
    workers: int
    llm: LLMSettings
    embedding: EmbeddingSettings
    cache: CachePolicy
    system_params: Mapping[str, Any] = field(default_factory=dict)
    qa_llm: LLMSettings | None = None
    judge_llm: LLMSettings | None = None
    profile_metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_slug(self.id, "target.id")
        if not isinstance(self.enabled, bool):
            raise SuiteConfigError(f"{self.id}: enabled must be boolean")
        _require_slug(self.subject_id, f"{self.id}.subject_id")
        _require_non_empty_str(self.subject_name, f"{self.id}.subject_name")
        if self.subject_type not in VALID_SUBJECT_TYPES:
            raise SuiteConfigError(f"{self.id}: invalid subject_type {self.subject_type!r}")
        _require_slug(self.config_group, f"{self.id}.config_group")
        if self.primary_cutoff not in self.cutoffs:
            raise SuiteConfigError(
                f"{self.id}: primary_cutoff {self.primary_cutoff} not in cutoffs {self.cutoffs}"
            )
        _require_positive_int(self.workers, f"{self.id}.workers")

    @property
    def run_dir_name(self) -> str:
        """Return canonical per-target subdirectory name."""
        return f"{self.subject_id}__{self.config_group}"

    def to_run_spec(
        self,
        *,
        run_date: str,
        context: RunSpecContext | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Serialize target configuration and provenance into ``run-spec.json`` format."""
        ctx = context if context is not None else RunSpecContext(**kwargs)
        config_group: dict[str, Any] = {
            "name": self.config_group,
            "description": self.description,
            "method_fingerprint": ctx.method_fingerprint,
            "deployment_id": ctx.deployment_id,
            "cutoffs": list(self.cutoffs),
            "primary_cutoff": self.primary_cutoff,
            "workers": self.workers,
            "sampling_config": str(self.sampling_config),
            "longmemeval_granularity": self.longmemeval_granularity,
            "llm": asdict(self.llm),
            "embedding": {**asdict(self.embedding), "digest": ctx.embedding_digest},
            "system_params": dict(self.system_params),
            "cache_policy": {**asdict(self.cache), "cache_dir": ctx.cache_dir},
        }
        if self.qa_llm is not None:
            config_group["qa_llm"] = asdict(self.qa_llm)
        if self.judge_llm is not None:
            config_group["judge_llm"] = asdict(self.judge_llm)
        if self.profile_metadata:
            config_group["profile_metadata"] = dict(self.profile_metadata)
        return {
            "schema_version": 1,
            "target_id": self.id,
            "run_date": run_date,
            "run_id": ctx.run_id,
            "subject": {
                "subject_id": self.subject_id,
                "subject_name": self.subject_name,
                "subject_type": self.subject_type,
                "repository": self.repository,
                "commit": ctx.subject_commit,
                "kit_commit": ctx.kit_commit,
            },
            "config_group": config_group,
            "selection": {
                "selection_key": ctx.selection_key,
                "selection_digest": ctx.selection_digest,
            },
        }


@dataclass(frozen=True)
class SuiteConfig:
    """Loaded and validated daily evaluation suite configuration."""

    suite_version: int
    timezone: str
    config_path: Path
    targets: tuple[TargetConfig, ...]

    def select_targets(
        self,
        *,
        target_ids: tuple[str, ...] = (),
        subjects: tuple[str, ...] = (),
        config_groups: tuple[str, ...] = (),
        include_disabled: bool = False,
    ) -> tuple[TargetConfig, ...]:
        """Filter configured targets by id, subject, or config_group."""
        known_ids = {target.id for target in self.targets}
        missing_ids = [item for item in target_ids if item not in known_ids]
        if missing_ids:
            raise SuiteConfigError(f"Unknown target id(s): {', '.join(missing_ids)}")
        explicit = bool(target_ids or subjects or config_groups)
        selected: list[TargetConfig] = []
        for target in self.targets:
            if not include_disabled and not explicit and not target.enabled:
                continue
            if target_ids and target.id not in target_ids:
                continue
            if (
                subjects
                and target.subject_id not in subjects
                and target.subject_name not in subjects
            ):
                continue
            if config_groups and target.config_group not in config_groups:
                continue
            selected.append(target)
        return tuple(selected)


DailySuiteConfig = SuiteConfig


def resolve_target(suite: SuiteConfig, target_id: str) -> TargetConfig:
    """Return the exact ``TargetConfig`` matching ``target_id`` or raise ``SuiteConfigError``."""
    cleaned = _require_non_empty_str(target_id, "target_id")
    for target in suite.targets:
        if target.id == cleaned:
            return target
    raise SuiteConfigError(f"Unknown target id: {cleaned}")


def _resolve_sampling_path(
    raw_path: str,
    config_path: Path,
    active_env: Mapping[str, str],
) -> Path:
    sampling_path = Path(raw_path)
    if sampling_path.is_absolute():
        return sampling_path
    candidates = [
        (config_path.parent / sampling_path).resolve(),
        (REPO_ROOT / "configs" / "sampling" / sampling_path.name).resolve(),
    ]
    kit_root = str(active_env.get("MINI8_KIT", "")).strip()
    if kit_root:
        kit = Path(kit_root)
        candidates.append((kit / "configs" / "sampling" / sampling_path).resolve())
        candidates.append((kit / "configs" / "sampling" / sampling_path.name).resolve())
    candidates.append((REPO_ROOT / "configs" / "suites" / sampling_path).resolve())
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _parse_llm_settings(raw: Mapping[str, Any], fallback: LLMSettings | None = None) -> LLMSettings:
    fb = fallback
    return LLMSettings(
        model=str(raw.get("model") or (fb.model if fb else "")),
        endpoint=str(raw.get("endpoint") or raw.get("base_url") or (fb.endpoint if fb else "")),
        max_tokens=int(raw.get("max_tokens", fb.max_tokens if fb else 65536)),
        thinking_enabled=bool(raw.get("thinking_enabled", fb.thinking_enabled if fb else False)),
        reasoning_effort=str(raw.get("reasoning_effort", fb.reasoning_effort if fb else "") or ""),
        temperature=float(raw.get("temperature", fb.temperature if fb else 0.0)),
        max_attempts=int(raw.get("max_attempts", fb.max_attempts if fb else 2)),
        attempt_timeout_seconds=float(
            raw.get("attempt_timeout_seconds", fb.attempt_timeout_seconds if fb else 120.0)
        ),
        deadline_seconds=float(raw.get("deadline_seconds", fb.deadline_seconds if fb else 245.0)),
        qa_timeout_seconds=float(
            raw.get("qa_timeout_seconds", fb.qa_timeout_seconds if fb else 180.0)
        ),
        rpm=float(raw.get("rpm", fb.rpm if fb else 45.0)),
    )


def _parse_optional_role_llm(
    merged: Mapping[str, Any],
    field_key: str,
    target_id: str,
    fallback: LLMSettings,
) -> LLMSettings | None:
    raw_role = merged.get(field_key)
    if not raw_role:
        return None
    if not isinstance(raw_role, Mapping):
        raise SuiteConfigError(f"{target_id}.{field_key} must be a mapping")
    return _parse_llm_settings(raw_role, fallback=fallback)


def _parse_target(
    item: Mapping[str, Any],
    defaults: Mapping[str, Any],
    config_path: Path,
    active_env: Mapping[str, str],
) -> TargetConfig:
    merged = _deep_merge(defaults, item)
    target_id = _require_slug(merged.get("id"), "target.id")
    subject_id = _require_slug(merged.get("subject_id"), f"{target_id}.subject_id")
    config_group = _require_slug(merged.get("config_group"), f"{target_id}.config_group")
    sampling_raw = _require_non_empty_str(
        merged.get("sampling_config", "../sampling/multi_dataset_sampling.daily-1152.yml"),
        f"{target_id}.sampling_config",
    )
    sampling_path = _resolve_sampling_path(sampling_raw, config_path, active_env)
    cutoffs = parse_cutoffs(merged.get("cutoffs", [50]), f"{target_id}.cutoffs")
    primary_cutoff = _require_positive_int(
        merged.get("primary_cutoff", cutoffs[-1]), f"{target_id}.primary_cutoff"
    )
    llm_raw = merged.get("llm") or {}
    embed_raw = merged.get("embedding") or {}
    cache_raw = merged.get("cache") or {}
    invalid_sections = (
        not isinstance(llm_raw, Mapping)
        or not isinstance(embed_raw, Mapping)
        or not isinstance(cache_raw, Mapping)
    )
    if invalid_sections:
        raise SuiteConfigError(f"{target_id}: llm, embedding, and cache must be mappings")
    llm = _parse_llm_settings(llm_raw)
    embedding = EmbeddingSettings(
        model=str(embed_raw.get("model", "")),
        endpoint=str(embed_raw.get("endpoint", "")),
        dimensions=int(embed_raw.get("dimensions", 1024)),
        max_attempts=int(embed_raw.get("max_attempts", 2)),
        attempt_timeout_seconds=float(embed_raw.get("attempt_timeout_seconds", 120.0)),
        deadline_seconds=float(embed_raw.get("deadline_seconds", 245.0)),
    )
    cache = CachePolicy(
        llm_cache_mode=str(cache_raw.get("llm_cache_mode", "read-write")),
        embedding_cache_mode=str(cache_raw.get("embedding_cache_mode", "read-write")),
        shared_llm_cache=bool(cache_raw.get("shared_llm_cache", True)),
        shared_embedding_cache=bool(cache_raw.get("shared_embedding_cache", True)),
    )
    system_params = merged.get("system_params") or {}
    if not isinstance(system_params, Mapping):
        raise SuiteConfigError(f"{target_id}.system_params must be a mapping")
    profile_metadata = merged.get("profile_metadata") or {}
    if not isinstance(profile_metadata, Mapping):
        raise SuiteConfigError(f"{target_id}.profile_metadata must be a mapping")
    return TargetConfig(
        id=target_id,
        enabled=bool(merged.get("enabled", True)),
        subject_id=subject_id,
        subject_name=_require_non_empty_str(
            merged.get("subject_name", subject_id), f"{target_id}.subject_name"
        ),
        subject_type=_require_non_empty_str(
            merged.get("subject_type", "agent_memory"), f"{target_id}.subject_type"
        ),
        repository=str(merged.get("repository", "")),
        config_group=config_group,
        description=str(merged.get("description", "")),
        sampling_config=sampling_path,
        longmemeval_granularity=_require_non_empty_str(
            merged.get("longmemeval_granularity", "turn"),
            f"{target_id}.longmemeval_granularity",
        ),
        cutoffs=cutoffs,
        primary_cutoff=primary_cutoff,
        workers=_resolve_workers(merged.get("workers", 5), f"{target_id}.workers"),
        llm=llm,
        embedding=embedding,
        cache=cache,
        system_params=dict(system_params),
        qa_llm=_parse_optional_role_llm(merged, "qa_llm", target_id, llm),
        judge_llm=_parse_optional_role_llm(merged, "judge_llm", target_id, llm),
        profile_metadata=dict(profile_metadata),
    )


def load_suite_config(
    path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> SuiteConfig:
    """Load and validate a declarative daily suite YAML file."""
    config_path = Path(path if path is not None else DEFAULT_SUITE_CONFIG).resolve()
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise SuiteConfigError("suite config root must be a YAML mapping")
    active_env = env if env is not None else os.environ
    resolved = expand_env(raw, active_env)
    suite_version = _require_positive_int(resolved.get("suite_version", 1), "suite_version")
    tz = _require_non_empty_str(resolved.get("timezone", "Asia/Shanghai"), "timezone")
    defaults = resolved.get("defaults") or {}
    if not isinstance(defaults, Mapping):
        raise SuiteConfigError("defaults must be a mapping")
    raw_targets = resolved.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise SuiteConfigError("targets must be a non-empty list")

    targets: list[TargetConfig] = []
    seen_ids: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    for item in raw_targets:
        if not isinstance(item, Mapping):
            raise SuiteConfigError("each target must be a mapping")
        target = _parse_target(item, defaults, config_path, active_env)
        if target.id in seen_ids:
            raise SuiteConfigError(f"duplicate target id: {target.id}")
        seen_ids.add(target.id)
        pair = (target.subject_id, target.config_group)
        if pair in seen_pairs:
            raise SuiteConfigError(
                f"duplicate (subject_id, config_group): "
                f"({target.subject_id}, {target.config_group})"
            )
        seen_pairs.add(pair)
        targets.append(target)

    return SuiteConfig(
        suite_version=suite_version,
        timezone=tz,
        config_path=config_path,
        targets=tuple(targets),
    )


__all__ = [
    "DEFAULT_SUITE_CONFIG",
    "VALID_CACHE_MODES",
    "VALID_SUBJECT_TYPES",
    "CachePolicy",
    "DailySuiteConfig",
    "EmbeddingSettings",
    "LLMSettings",
    "RunSpecContext",
    "SuiteConfig",
    "SuiteConfigError",
    "TargetConfig",
    "expand_env",
    "load_suite_config",
    "parse_cutoffs",
    "resolve_target",
]
