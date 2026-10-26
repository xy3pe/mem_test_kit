"""Canonical serialization and shared LongMemEval data contracts.

The objects here are deliberately inert. They validate structural identity fields but do not
read configuration, perform IO, or execute evaluation stages.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from typing import Any, Optional


class ContractError(ValueError):
    """A contract value is malformed or cannot be serialized canonically."""


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize a contract value as stable, compact UTF-8 JSON."""

    normalized = _canonical_value(value)
    try:
        text = json.dumps(
            normalized,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise ContractError(f"value is not canonically serializable: {exc}") from exc
    return text.encode("utf-8")


def canonical_sha256(value: Any) -> str:
    """Return the lowercase SHA-256 digest of canonical JSON bytes."""

    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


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
        return {
            item.name: _canonical_value(getattr(value, item.name))
            for item in fields(value)
        }
    if isinstance(value, Mapping):
        result = {}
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


def _require_text(value: Any, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be a non-empty string")


def _require_sha256(value: Any, name: str) -> None:
    if not isinstance(value, str) or len(value) != 64 or value.lower() != value:
        raise ContractError(f"{name} must be a lowercase 64-character SHA-256")
    try:
        int(value, 16)
    except ValueError as exc:
        raise ContractError(f"{name} must be hexadecimal") from exc


def _require_nonnegative_int(value: Any, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ContractError(f"{name} must be a non-negative integer")


@dataclass(frozen=True)
class TokenLimit:
    """Whether a model response has an explicit business-side token cap."""

    enabled: bool
    max_tokens: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ContractError("token limit enabled must be boolean")
        if self.enabled:
            if (
                not isinstance(self.max_tokens, int)
                or isinstance(self.max_tokens, bool)
                or self.max_tokens <= 0
            ):
                raise ContractError("enabled token limit requires a positive max_tokens")
        elif self.max_tokens is not None:
            raise ContractError("disabled token limit must not define max_tokens")

    @property
    def effective(self) -> Any:
        return self.max_tokens if self.enabled else "upstream_default"


@dataclass(frozen=True)
class DatasetSpec:
    dataset_id: str
    version: str
    content_sha256: str

    def __post_init__(self) -> None:
        _require_text(self.dataset_id, "dataset_id")
        _require_text(self.version, "dataset version")
        _require_sha256(self.content_sha256, "dataset content_sha256")


@dataclass(frozen=True)
class ProtocolSpec:
    protocol_id: str
    version: str
    parameters: Mapping[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        _require_text(self.protocol_id, "protocol_id")
        _require_text(self.version, "protocol version")
        if self.parameters is None:
            object.__setattr__(self, "parameters", {})
        if not isinstance(self.parameters, Mapping):
            raise ContractError("protocol parameters must be a mapping")


@dataclass(frozen=True)
class MemorySpec:
    memory_id: str
    version: str
    config_sha256: str
    feature_set: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.memory_id, "memory_id")
        _require_text(self.version, "memory version")
        _require_sha256(self.config_sha256, "memory config_sha256")
        if any(not isinstance(item, str) or not item for item in self.feature_set):
            raise ContractError("memory feature names must be non-empty strings")


@dataclass(frozen=True)
class PromptSpec:
    prompt_id: str
    version: str
    template_sha256: str

    def __post_init__(self) -> None:
        _require_text(self.prompt_id, "prompt_id")
        _require_text(self.version, "prompt version")
        _require_sha256(self.template_sha256, "prompt template_sha256")


@dataclass(frozen=True)
class ChatModelSpec:
    model: str
    reasoning_effort: Optional[str]
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: TokenLimit = TokenLimit(False)
    parameters: Mapping[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        _require_text(self.model, "chat model")
        if self.reasoning_effort is not None:
            _require_text(self.reasoning_effort, "reasoning_effort")
        if self.temperature is not None and (
            not isinstance(self.temperature, (int, float))
            or isinstance(self.temperature, bool)
            or not math.isfinite(float(self.temperature))
        ):
            raise ContractError("temperature must be finite")
        if self.top_p is not None and (
            not isinstance(self.top_p, (int, float))
            or isinstance(self.top_p, bool)
            or not math.isfinite(float(self.top_p))
            or not 0 <= float(self.top_p) <= 1
        ):
            raise ContractError("top_p must be between 0 and 1")
        if self.parameters is None:
            object.__setattr__(self, "parameters", {})
        if not isinstance(self.parameters, Mapping):
            raise ContractError("chat model parameters must be a mapping")


@dataclass(frozen=True)
class EmbeddingModelSpec:
    model: str
    dimensions: Optional[int] = None
    normalize: bool = False
    batch_size: int = 1
    parameters: Mapping[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        _require_text(self.model, "embedding model")
        if self.dimensions is not None and (
            not isinstance(self.dimensions, int)
            or isinstance(self.dimensions, bool)
            or self.dimensions <= 0
        ):
            raise ContractError("embedding dimensions must be positive")
        if not isinstance(self.normalize, bool):
            raise ContractError("embedding normalize must be boolean")
        if not isinstance(self.batch_size, int) or isinstance(self.batch_size, bool):
            raise ContractError("embedding batch_size must be an integer")
        if self.batch_size <= 0:
            raise ContractError("embedding batch_size must be positive")
        if self.parameters is None:
            object.__setattr__(self, "parameters", {})
        if not isinstance(self.parameters, Mapping):
            raise ContractError("embedding parameters must be a mapping")


@dataclass(frozen=True)
class MethodManifest:
    schema_version: int
    method_id: str
    method_version: str
    dataset: DatasetSpec
    protocol: ProtocolSpec
    memory: MemorySpec
    prompts: Mapping[str, PromptSpec]
    chat_models: Mapping[str, ChatModelSpec]
    stage_request_profiles: Mapping[str, str]
    embedding_model: EmbeddingModelSpec
    request_contract_version: str
    code_allowlist: Mapping[str, str]

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError("unsupported method manifest schema_version")
        _require_text(self.method_id, "method_id")
        _require_text(self.method_version, "method_version")
        _require_text(self.request_contract_version, "request_contract_version")
        if not isinstance(self.prompts, Mapping) or not self.prompts:
            raise ContractError("manifest prompts must be a non-empty mapping")
        if any(
            not isinstance(stage, str) or not stage or not isinstance(item, PromptSpec)
            for stage, item in self.prompts.items()
        ):
            raise ContractError("manifest prompts must contain PromptSpec values")
        if not isinstance(self.chat_models, Mapping) or not self.chat_models:
            raise ContractError("manifest chat_models must be a non-empty mapping")
        if any(
            not isinstance(stage, str) or not stage or not isinstance(item, ChatModelSpec)
            for stage, item in self.chat_models.items()
        ):
            raise ContractError("manifest chat_models must contain ChatModelSpec values")
        if not isinstance(self.stage_request_profiles, Mapping):
            raise ContractError("stage_request_profiles must be a mapping")
        if set(self.stage_request_profiles) != set(self.prompts) | set(self.chat_models):
            raise ContractError(
                "stage_request_profiles must map every prompt and chat-model stage"
            )
        if any(
            not isinstance(profile, str) or not profile
            for profile in self.stage_request_profiles.values()
        ):
            raise ContractError("stage request profiles must contain non-empty strings")
        if not isinstance(self.code_allowlist, Mapping):
            raise ContractError("code_allowlist must be a mapping")


@dataclass(frozen=True)
class ExperimentSpec:
    schema_version: int
    experiment_id: str
    run_mode: str
    method_fingerprint: str
    dataset_sha256: str
    sample_ids: tuple[int, ...]
    artifact_profile: str
    cache_mode: str

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError("unsupported experiment schema_version")
        _require_text(self.experiment_id, "experiment_id")
        _require_text(self.run_mode, "run_mode")
        _require_sha256(self.method_fingerprint, "method_fingerprint")
        _require_sha256(self.dataset_sha256, "dataset_sha256")
        if any(not isinstance(item, int) or item < 0 for item in self.sample_ids):
            raise ContractError("sample_ids must contain non-negative integers")
        _require_text(self.artifact_profile, "artifact_profile")
        _require_text(self.cache_mode, "cache_mode")


@dataclass(frozen=True)
class RuntimeProfile:
    schema_version: int
    scheduler_mode: str
    lanes: int
    workers_per_lane: int
    max_concurrency: int
    business_attempts: int
    request_timeout_seconds: float
    backoff_seconds: tuple[float, ...]
    artifact_profile: str

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError("unsupported runtime profile schema_version")
        _require_text(self.scheduler_mode, "scheduler_mode")
        for name in ("lanes", "workers_per_lane", "max_concurrency", "business_attempts"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ContractError(f"{name} must be positive")
        if self.request_timeout_seconds <= 0:
            raise ContractError("request_timeout_seconds must be positive")
        if any(item < 0 for item in self.backoff_seconds):
            raise ContractError("backoff_seconds cannot contain negative values")
        _require_text(self.artifact_profile, "artifact_profile")


@dataclass(frozen=True)
class DeploymentContract:
    schema_version: int
    topology: tuple[str, ...]
    processes: tuple[str, ...]
    routes: tuple[str, ...]
    listeners: tuple[str, ...]
    runtime_config_schema_sha256: str
    cache_schema_sha256: str

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError("unsupported deployment contract schema_version")
        for name in ("topology", "processes", "routes", "listeners"):
            values = getattr(self, name)
            if any(not isinstance(item, str) or not item for item in values):
                raise ContractError(f"{name} entries must be non-empty strings")
        _require_sha256(
            self.runtime_config_schema_sha256, "runtime_config_schema_sha256"
        )
        _require_sha256(self.cache_schema_sha256, "cache_schema_sha256")


@dataclass(frozen=True)
class ProviderPolicy:
    provider: str
    max_concurrency: int
    max_inflight_per_key: int
    rpm_limit: int
    tpm_limit: int
    business_attempts: Mapping[str, Mapping[str, int]]
    request_timeout_seconds: float
    backoff_seconds: tuple[float, ...]
    rate_limit_cooldown_seconds: float
    key_pool_revision: str
    cache_mode: str
    cache_reader_connections: int

    def __post_init__(self) -> None:
        _require_text(self.provider, "provider")
        if not isinstance(self.max_concurrency, int) or self.max_concurrency <= 0:
            raise ContractError("provider max_concurrency must be positive")
        if (
            not isinstance(self.max_inflight_per_key, int)
            or isinstance(self.max_inflight_per_key, bool)
            or self.max_inflight_per_key <= 0
        ):
            raise ContractError("provider max_inflight_per_key must be positive")
        _require_nonnegative_int(self.rpm_limit, "provider rpm_limit")
        _require_nonnegative_int(self.tpm_limit, "provider tpm_limit")
        if not isinstance(self.business_attempts, Mapping) or not self.business_attempts:
            raise ContractError("provider business_attempts must be a non-empty mapping")
        for profile, limits in self.business_attempts.items():
            _require_text(profile, "provider business attempt profile")
            if not isinstance(limits, Mapping) or not limits:
                raise ContractError(
                    "provider business attempt limits must be a non-empty mapping"
                )
            for name, value in limits.items():
                _require_text(name, "provider business attempt field")
                if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                    raise ContractError(
                        "provider business attempt limits must be positive integers"
                    )
        if self.request_timeout_seconds <= 0:
            raise ContractError("provider request timeout must be positive")
        if any(item < 0 for item in self.backoff_seconds):
            raise ContractError("provider backoff cannot be negative")
        if self.rate_limit_cooldown_seconds < 0:
            raise ContractError("provider cooldown cannot be negative")
        _require_text(self.key_pool_revision, "key_pool_revision")
        _require_text(self.cache_mode, "cache_mode")
        if (
            not isinstance(self.cache_reader_connections, int)
            or isinstance(self.cache_reader_connections, bool)
            or not 1 <= self.cache_reader_connections <= 32
        ):
            raise ContractError("cache_reader_connections must be between 1 and 32")


@dataclass(frozen=True)
class RuntimeStateSnapshot:
    captured_at: str
    key_states: Mapping[str, str]
    inflight: int
    queue_depth: int

    def __post_init__(self) -> None:
        _require_text(self.captured_at, "captured_at")
        if not isinstance(self.key_states, Mapping):
            raise ContractError("key_states must be a mapping")
        _require_nonnegative_int(self.inflight, "inflight")
        _require_nonnegative_int(self.queue_depth, "queue_depth")


@dataclass(frozen=True)
class ArtifactRef:
    path: str
    sha256: str
    size: int
    media_type: str = "application/octet-stream"

    def __post_init__(self) -> None:
        _require_text(self.path, "artifact path")
        _require_sha256(self.sha256, "artifact sha256")
        _require_nonnegative_int(self.size, "artifact size")
        _require_text(self.media_type, "artifact media_type")


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"
    INFRA_DEFERRED = "infra_deferred"


@dataclass(frozen=True)
class StageResult:
    status: StageStatus
    artifacts: tuple[ArtifactRef, ...] = ()
    metrics: Mapping[str, float] = None  # type: ignore[assignment]
    diagnostics: Mapping[str, str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if not isinstance(self.status, StageStatus):
            raise ContractError("stage result status must be StageStatus")
        if any(not isinstance(item, ArtifactRef) for item in self.artifacts):
            raise ContractError("stage result artifacts must be ArtifactRef values")
        if self.metrics is None:
            object.__setattr__(self, "metrics", {})
        if self.diagnostics is None:
            object.__setattr__(self, "diagnostics", {})
        if not isinstance(self.metrics, Mapping) or not isinstance(
            self.diagnostics, Mapping
        ):
            raise ContractError("stage result metrics/diagnostics must be mappings")


@dataclass(frozen=True)
class StageState:
    stage_execution_id: str
    run_id: str
    sample_id: Optional[int]
    sample_attempt: int
    stage_name: str
    input_sha256: str
    status: StageStatus
    updated_at: str
    result: Optional[StageResult] = None

    def __post_init__(self) -> None:
        _require_text(self.stage_execution_id, "stage_execution_id")
        _require_text(self.run_id, "run_id")
        if self.sample_id is not None and (
            not isinstance(self.sample_id, int) or self.sample_id < 0
        ):
            raise ContractError("sample_id must be a non-negative integer")
        if (
            not isinstance(self.sample_attempt, int)
            or isinstance(self.sample_attempt, bool)
            or self.sample_attempt < 0
        ):
            raise ContractError("sample_attempt must be a non-negative integer")
        _require_text(self.stage_name, "stage_name")
        _require_sha256(self.input_sha256, "stage input_sha256")
        if not isinstance(self.status, StageStatus):
            raise ContractError("stage status must be StageStatus")
        _require_text(self.updated_at, "updated_at")
        if self.result is not None and self.result.status != self.status:
            raise ContractError("stage state and result statuses must match")


@dataclass(frozen=True)
class Lease:
    resource_id: str
    owner_id: str
    token: str
    epoch: int
    expires_at: str

    def __post_init__(self) -> None:
        _require_text(self.resource_id, "lease resource_id")
        _require_text(self.owner_id, "lease owner_id")
        _require_text(self.token, "lease token")
        if not isinstance(self.epoch, int) or self.epoch <= 0:
            raise ContractError("lease epoch must be positive")
        _require_text(self.expires_at, "lease expires_at")
