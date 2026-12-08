"""Declarative configuration loader for daily multi-subject evaluations."""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

VALID_SUBJECT_TYPES = frozenset({"agent_memory", "competitor"})
VALID_CACHE_MODES = frozenset({"read-write", "read-only", "bypass"})
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
_SLUG_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


class SuiteConfigError(ValueError):
    """Raised when the daily suite configuration is invalid."""


def expand_env(value: Any, env: Mapping[str, str]) -> Any:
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
    if isinstance(value, bool):
        raise SuiteConfigError(f"{field_name} must be a positive integer")
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            raise SuiteConfigError(f"{field_name} must be a positive integer")
        value = int(text)
    if not isinstance(value, int) or value <= 0:
        raise SuiteConfigError(f"{field_name} must be a positive integer")
    return value


def _require_positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise SuiteConfigError(f"{field_name} must be a positive number")
    if isinstance(value, str):
        text = value.strip()
        try:
            value = float(text)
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
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        values = [int(part) for part in parts]
    elif isinstance(raw, (list, tuple)):
        values = []
        for item in raw:
            values.append(_require_positive_int(item, field_name))
    else:
        raise SuiteConfigError(f"{field_name} must be a list of positive integers")
    if not values:
        raise SuiteConfigError(f"{field_name} must not be empty")
    ordered = tuple(sorted(set(values)))
    if any(item <= 0 for item in ordered):
        raise SuiteConfigError(f"{field_name} must contain positive integers")
    return ordered


@dataclass(frozen=True)
class LLMSettings:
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
        if isinstance(self.temperature, bool) or not isinstance(
            self.temperature, (int, float)
        ):
            raise SuiteConfigError("llm.temperature must be numeric")
        _require_positive_int(self.max_attempts, "llm.max_attempts")
        _require_positive_float(
            self.attempt_timeout_seconds, "llm.attempt_timeout_seconds"
        )
        _require_positive_float(self.deadline_seconds, "llm.deadline_seconds")
        _require_positive_float(self.qa_timeout_seconds, "llm.qa_timeout_seconds")
        _require_positive_float(self.rpm, "llm.rpm")


@dataclass(frozen=True)
class EmbeddingSettings:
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
        _require_positive_float(
            self.attempt_timeout_seconds, "embedding.attempt_timeout_seconds"
        )
        _require_positive_float(self.deadline_seconds, "embedding.deadline_seconds")


@dataclass(frozen=True)
class CachePolicy:
    llm_cache_mode: str = "read-write"
    embedding_cache_mode: str = "read-write"
    shared_llm_cache: bool = True
    shared_embedding_cache: bool = True

    def __post_init__(self) -> None:
        if self.llm_cache_mode not in VALID_CACHE_MODES:
            raise SuiteConfigError(f"invalid llm_cache_mode: {self.llm_cache_mode}")
        if self.embedding_cache_mode not in VALID_CACHE_MODES:
            raise SuiteConfigError(
                f"invalid embedding_cache_mode: {self.embedding_cache_mode}"
            )


@dataclass(frozen=True)
class TargetConfig:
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
            raise SuiteConfigError(
                f"{self.id}: invalid subject_type {self.subject_type!r}"
            )
        _require_slug(self.config_group, f"{self.id}.config_group")
        if self.primary_cutoff not in self.cutoffs:
            raise SuiteConfigError(
                f"{self.id}: primary_cutoff {self.primary_cutoff} not in cutoffs {self.cutoffs}"
            )
        _require_positive_int(self.workers, f"{self.id}.workers")

    @property
    def run_dir_name(self) -> str:
        return f"{self.subject_id}__{self.config_group}"

    def to_run_spec(
        self,
        *,
        run_date: str,
        run_id: str = "",
        kit_commit: str = "",
        subject_commit: str = "",
        method_fingerprint: str = "",
        deployment_id: str = "",
        selection_digest: str = "",
        selection_key: str = "",
        cache_dir: str = "",
        embedding_digest: str = "",
    ) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "target_id": self.id,
            "run_date": run_date,
            "run_id": run_id,
            "subject": {
                "subject_id": self.subject_id,
                "subject_name": self.subject_name,
                "subject_type": self.subject_type,
                "repository": self.repository,
                "commit": subject_commit,
                "kit_commit": kit_commit,
            },
            "config_group": {
                "name": self.config_group,
                "description": self.description,
                "method_fingerprint": method_fingerprint,
                "deployment_id": deployment_id,
                "cutoffs": list(self.cutoffs),
                "primary_cutoff": self.primary_cutoff,
                "workers": self.workers,
                "sampling_config": str(self.sampling_config),
                "longmemeval_granularity": self.longmemeval_granularity,
                "llm": asdict(self.llm),
                **(
                    {"qa_llm": asdict(self.qa_llm)}
                    if self.qa_llm is not None
                    else {}
                ),
                **(
                    {"judge_llm": asdict(self.judge_llm)}
                    if self.judge_llm is not None
                    else {}
                ),
                "embedding": {
                    **asdict(self.embedding),
                    "digest": embedding_digest,
                },
                "system_params": dict(self.system_params),
                **(
                    {"profile_metadata": dict(self.profile_metadata)}
                    if self.profile_metadata
                    else {}
                ),
                "cache_policy": {
                    **asdict(self.cache),
                    "cache_dir": cache_dir,
                },
            },
            "selection": {
                "selection_key": selection_key,
                "selection_digest": selection_digest,
            },
        }


@dataclass(frozen=True)
class DailySuiteConfig:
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
        selected: list[TargetConfig] = []
        known_ids = {t.id for t in self.targets}
        missing_ids = [item for item in target_ids if item not in known_ids]
        if missing_ids:
            raise SuiteConfigError(f"Unknown target id(s): {', '.join(missing_ids)}")
        explicit = bool(target_ids or subjects or config_groups)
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


def load_suite_config(
    path: str | Path,
    *,
    env: Mapping[str, str] | None = None,
) -> DailySuiteConfig:
    config_path = Path(path).resolve()
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise SuiteConfigError("suite config root must be a YAML mapping")
    resolved = expand_env(raw, env if env is not None else os.environ)
    suite_version = _require_positive_int(
        resolved.get("suite_version", 1), "suite_version"
    )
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
        merged = _deep_merge(defaults, item)
        target_id = _require_slug(merged.get("id"), "target.id")
        if target_id in seen_ids:
            raise SuiteConfigError(f"duplicate target id: {target_id}")
        seen_ids.add(target_id)

        subject_id = _require_slug(merged.get("subject_id"), f"{target_id}.subject_id")
        config_group = _require_slug(
            merged.get("config_group"), f"{target_id}.config_group"
        )
        if (subject_id, config_group) in seen_pairs:
            raise SuiteConfigError(
                f"duplicate (subject_id, config_group): ({subject_id}, {config_group})"
            )
        seen_pairs.add((subject_id, config_group))

        sampling_raw = _require_non_empty_str(
            merged.get(
                "sampling_config",
                "../template/evaluation/configs/multi_dataset_sampling.daily.yml",
            ),
            f"{target_id}.sampling_config",
        )
        sampling_path = Path(sampling_raw)
        if not sampling_path.is_absolute():
            candidate = (config_path.parent / sampling_path).resolve()
            if not candidate.is_file():
                active_env = env if env is not None else os.environ
                kit_root = str(active_env.get("MINI8_KIT", "")).strip()
                if kit_root:
                    alt = (Path(kit_root) / "local-mini8" / sampling_path).resolve()
                    if alt.is_file():
                        candidate = alt
            sampling_path = candidate

        cutoffs = parse_cutoffs(merged.get("cutoffs", [50]), f"{target_id}.cutoffs")
        primary_cutoff = _require_positive_int(
            merged.get("primary_cutoff", cutoffs[-1]), f"{target_id}.primary_cutoff"
        )

        llm_raw = merged.get("llm") or {}
        embed_raw = merged.get("embedding") or {}
        cache_raw = merged.get("cache") or {}
        if (
            not isinstance(llm_raw, Mapping)
            or not isinstance(embed_raw, Mapping)
            or not isinstance(cache_raw, Mapping)
        ):
            raise SuiteConfigError(
                f"{target_id}: llm, embedding, and cache must be mappings"
            )

        llm = LLMSettings(
            model=str(llm_raw.get("model", "")),
            endpoint=str(llm_raw.get("endpoint", "")),
            max_tokens=int(llm_raw.get("max_tokens", 65536)),
            thinking_enabled=bool(llm_raw.get("thinking_enabled", False)),
            reasoning_effort=str(llm_raw.get("reasoning_effort", "") or ""),
            temperature=float(llm_raw.get("temperature", 0.0)),
            max_attempts=int(llm_raw.get("max_attempts", 2)),
            attempt_timeout_seconds=float(
                llm_raw.get("attempt_timeout_seconds", 120.0)
            ),
            deadline_seconds=float(llm_raw.get("deadline_seconds", 245.0)),
            qa_timeout_seconds=float(llm_raw.get("qa_timeout_seconds", 180.0)),
            rpm=float(llm_raw.get("rpm", 45.0)),
        )
        embedding = EmbeddingSettings(
            model=str(embed_raw.get("model", "")),
            endpoint=str(embed_raw.get("endpoint", "")),
            dimensions=int(embed_raw.get("dimensions", 1024)),
            max_attempts=int(embed_raw.get("max_attempts", 2)),
            attempt_timeout_seconds=float(
                embed_raw.get("attempt_timeout_seconds", 120.0)
            ),
            deadline_seconds=float(embed_raw.get("deadline_seconds", 245.0)),
        )
        cache = CachePolicy(
            llm_cache_mode=str(cache_raw.get("llm_cache_mode", "read-write")),
            embedding_cache_mode=str(
                cache_raw.get("embedding_cache_mode", "read-write")
            ),
            shared_llm_cache=bool(cache_raw.get("shared_llm_cache", True)),
            shared_embedding_cache=bool(cache_raw.get("shared_embedding_cache", True)),
        )
        system_params = merged.get("system_params") or {}
        if not isinstance(system_params, Mapping):
            raise SuiteConfigError(f"{target_id}.system_params must be a mapping")
        profile_metadata = merged.get("profile_metadata") or {}
        if not isinstance(profile_metadata, Mapping):
            raise SuiteConfigError(f"{target_id}.profile_metadata must be a mapping")

        def _parse_optional_llm(field_key: str) -> LLMSettings | None:
            raw_role = merged.get(field_key)
            if not raw_role:
                return None
            if not isinstance(raw_role, Mapping):
                raise SuiteConfigError(f"{target_id}.{field_key} must be a mapping")
            return LLMSettings(
                model=str(raw_role.get("model") or llm.model),
                endpoint=str(raw_role.get("endpoint") or raw_role.get("base_url") or llm.endpoint),
                max_tokens=int(raw_role.get("max_tokens", llm.max_tokens)),
                thinking_enabled=bool(raw_role.get("thinking_enabled", llm.thinking_enabled)),
                reasoning_effort=str(raw_role.get("reasoning_effort", llm.reasoning_effort) or ""),
                temperature=float(raw_role.get("temperature", llm.temperature)),
                max_attempts=int(raw_role.get("max_attempts", llm.max_attempts)),
                attempt_timeout_seconds=float(raw_role.get("attempt_timeout_seconds", llm.attempt_timeout_seconds)),
                deadline_seconds=float(raw_role.get("deadline_seconds", llm.deadline_seconds)),
                qa_timeout_seconds=float(raw_role.get("qa_timeout_seconds", llm.qa_timeout_seconds)),
                rpm=float(raw_role.get("rpm", llm.rpm)),
            )

        qa_llm = _parse_optional_llm("qa_llm")
        judge_llm = _parse_optional_llm("judge_llm")

        targets.append(
            TargetConfig(
                id=target_id,
                enabled=bool(merged.get("enabled", True)),
                subject_id=subject_id,
                subject_name=_require_non_empty_str(
                    merged.get("subject_name", subject_id), f"{target_id}.subject_name"
                ),
                subject_type=_require_non_empty_str(
                    merged.get("subject_type", "agent_memory"),
                    f"{target_id}.subject_type",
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
                workers=_resolve_workers(
                    merged.get("workers", 5), f"{target_id}.workers"
                ),
                llm=llm,
                embedding=embedding,
                cache=cache,
                system_params=dict(system_params),
                qa_llm=qa_llm,
                judge_llm=judge_llm,
                profile_metadata=dict(profile_metadata),
            )
        )

    return DailySuiteConfig(
        suite_version=suite_version,
        timezone=tz,
        config_path=config_path,
        targets=tuple(targets),
    )
