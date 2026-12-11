"""Shared evaluation specification, manifest, runtime profile, and stage contracts.

The objects here are deliberately inert: they validate structural identity fields
without reading configuration, performing IO, or executing evaluation stages.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from mem_eval.common.contracts.serialization import (
    ContractError,
    canonical_json_bytes,
    canonical_sha256,
    require_nonnegative_int,
    require_positive_int,
    require_sha256,
    require_text,
)


def _validate_finite_float(value: Any, name: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
    ):
        raise ContractError(f"{name} must be finite")
    return float(value)


def _validate_stage_map(mapping: Any, *, expected_type: type[Any], label: str) -> None:
    if not isinstance(mapping, Mapping) or not mapping:
        raise ContractError(f"manifest {label} must be a non-empty mapping")
    if any(
        not isinstance(stage, str) or not stage or not isinstance(item, expected_type)
        for stage, item in mapping.items()
    ):
        raise ContractError(f"manifest {label} must contain {expected_type.__name__} values")


def _validate_business_attempts(business_attempts: Any) -> None:
    if not isinstance(business_attempts, Mapping) or not business_attempts:
        raise ContractError("provider business_attempts must be a non-empty mapping")
    for profile, limits in business_attempts.items():
        require_text(profile, "provider business attempt profile")
        if not isinstance(limits, Mapping) or not limits:
            raise ContractError("provider business attempt limits must be a non-empty mapping")
        for name, value in limits.items():
            require_text(name, "provider business attempt field")
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ContractError("provider business attempt limits must be positive integers")


@dataclass(frozen=True)
class TokenLimit:
    """Whether a model response has an explicit business-side token cap."""

    enabled: bool
    max_tokens: int | None = None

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
    def effective(self) -> int | str:
        return (
            self.max_tokens if self.enabled and self.max_tokens is not None else "upstream_default"
        )


@dataclass(frozen=True)
class DatasetSpec:
    dataset_id: str
    version: str
    content_sha256: str

    def __post_init__(self) -> None:
        require_text(self.dataset_id, "dataset_id")
        require_text(self.version, "dataset version")
        require_sha256(self.content_sha256, "dataset content_sha256")


@dataclass(frozen=True)
class ProtocolSpec:
    protocol_id: str
    version: str
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_text(self.protocol_id, "protocol_id")
        require_text(self.version, "protocol version")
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
        require_text(self.memory_id, "memory_id")
        require_text(self.version, "memory version")
        require_sha256(self.config_sha256, "memory config_sha256")
        if any(not isinstance(item, str) or not item for item in self.feature_set):
            raise ContractError("memory feature names must be non-empty strings")


@dataclass(frozen=True)
class PromptSpec:
    prompt_id: str
    version: str
    template_sha256: str

    def __post_init__(self) -> None:
        require_text(self.prompt_id, "prompt_id")
        require_text(self.version, "prompt version")
        require_sha256(self.template_sha256, "prompt template_sha256")


@dataclass(frozen=True)
class ChatModelSpec:
    model: str
    reasoning_effort: str | None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: TokenLimit = TokenLimit(False)
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_text(self.model, "chat model")
        if self.reasoning_effort is not None:
            require_text(self.reasoning_effort, "reasoning_effort")
        if self.temperature is not None:
            _validate_finite_float(self.temperature, "temperature")
        if self.top_p is not None:
            top_p = _validate_finite_float(self.top_p, "top_p")
            if not 0 <= top_p <= 1:
                raise ContractError("top_p must be between 0 and 1")
        if self.parameters is None:
            object.__setattr__(self, "parameters", {})
        if not isinstance(self.parameters, Mapping):
            raise ContractError("chat model parameters must be a mapping")


@dataclass(frozen=True)
class EmbeddingModelSpec:
    model: str
    dimensions: int | None = None
    normalize: bool = False
    batch_size: int = 1
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_text(self.model, "embedding model")
        if self.dimensions is not None:
            require_positive_int(self.dimensions, "embedding dimensions")
        if not isinstance(self.normalize, bool):
            raise ContractError("embedding normalize must be boolean")
        require_positive_int(self.batch_size, "embedding batch_size")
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
        require_text(self.method_id, "method_id")
        require_text(self.method_version, "method_version")
        require_text(self.request_contract_version, "request_contract_version")
        _validate_stage_map(self.prompts, expected_type=PromptSpec, label="prompts")
        _validate_stage_map(self.chat_models, expected_type=ChatModelSpec, label="chat_models")
        if not isinstance(self.stage_request_profiles, Mapping):
            raise ContractError("stage_request_profiles must be a mapping")
        if set(self.stage_request_profiles) != set(self.prompts) | set(self.chat_models):
            raise ContractError("stage_request_profiles must map every prompt and chat-model stage")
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
        require_text(self.experiment_id, "experiment_id")
        require_text(self.run_mode, "run_mode")
        require_sha256(self.method_fingerprint, "method_fingerprint")
        require_sha256(self.dataset_sha256, "dataset_sha256")
        if any(
            not isinstance(item, int) or isinstance(item, bool) or item < 0
            for item in self.sample_ids
        ):
            raise ContractError("sample_ids must contain non-negative integers")
        require_text(self.artifact_profile, "artifact_profile")
        require_text(self.cache_mode, "cache_mode")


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
        require_text(self.scheduler_mode, "scheduler_mode")
        for name in ("lanes", "workers_per_lane", "max_concurrency", "business_attempts"):
            require_positive_int(getattr(self, name), name)
        if self.request_timeout_seconds <= 0:
            raise ContractError("request_timeout_seconds must be positive")
        if any(item < 0 for item in self.backoff_seconds):
            raise ContractError("backoff_seconds cannot contain negative values")
        require_text(self.artifact_profile, "artifact_profile")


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
        require_sha256(self.runtime_config_schema_sha256, "runtime_config_schema_sha256")
        require_sha256(self.cache_schema_sha256, "cache_schema_sha256")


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
        require_text(self.provider, "provider")
        require_positive_int(self.max_concurrency, "provider max_concurrency")
        require_positive_int(self.max_inflight_per_key, "provider max_inflight_per_key")
        require_nonnegative_int(self.rpm_limit, "provider rpm_limit")
        require_nonnegative_int(self.tpm_limit, "provider tpm_limit")
        _validate_business_attempts(self.business_attempts)
        if self.request_timeout_seconds <= 0:
            raise ContractError("provider request timeout must be positive")
        if any(item < 0 for item in self.backoff_seconds):
            raise ContractError("provider backoff cannot be negative")
        if self.rate_limit_cooldown_seconds < 0:
            raise ContractError("provider cooldown cannot be negative")
        require_text(self.key_pool_revision, "key_pool_revision")
        require_text(self.cache_mode, "cache_mode")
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
        require_text(self.captured_at, "captured_at")
        if not isinstance(self.key_states, Mapping):
            raise ContractError("key_states must be a mapping")
        require_nonnegative_int(self.inflight, "inflight")
        require_nonnegative_int(self.queue_depth, "queue_depth")


@dataclass(frozen=True)
class ArtifactRef:
    path: str
    sha256: str
    size: int
    media_type: str = "application/octet-stream"

    def __post_init__(self) -> None:
        require_text(self.path, "artifact path")
        require_sha256(self.sha256, "artifact sha256")
        require_nonnegative_int(self.size, "artifact size")
        require_text(self.media_type, "artifact media_type")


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
    metrics: Mapping[str, float] = field(default_factory=dict)
    diagnostics: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.status, StageStatus):
            raise ContractError("stage result status must be StageStatus")
        if any(not isinstance(item, ArtifactRef) for item in self.artifacts):
            raise ContractError("stage result artifacts must be ArtifactRef values")
        if self.metrics is None:
            object.__setattr__(self, "metrics", {})
        if self.diagnostics is None:
            object.__setattr__(self, "diagnostics", {})
        if not isinstance(self.metrics, Mapping) or not isinstance(self.diagnostics, Mapping):
            raise ContractError("stage result metrics/diagnostics must be mappings")


@dataclass(frozen=True)
class StageState:
    stage_execution_id: str
    run_id: str
    sample_id: int | None
    sample_attempt: int
    stage_name: str
    input_sha256: str
    status: StageStatus
    updated_at: str
    result: StageResult | None = None

    def __post_init__(self) -> None:
        require_text(self.stage_execution_id, "stage_execution_id")
        require_text(self.run_id, "run_id")
        if self.sample_id is not None:
            require_nonnegative_int(self.sample_id, "sample_id")
        require_nonnegative_int(self.sample_attempt, "sample_attempt")
        require_text(self.stage_name, "stage_name")
        require_sha256(self.input_sha256, "stage input_sha256")
        if not isinstance(self.status, StageStatus):
            raise ContractError("stage status must be StageStatus")
        require_text(self.updated_at, "updated_at")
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
        require_text(self.resource_id, "lease resource_id")
        require_text(self.owner_id, "lease owner_id")
        require_text(self.token, "lease token")
        require_positive_int(self.epoch, "lease epoch")
        require_text(self.expires_at, "lease expires_at")


__all__ = [
    "ArtifactRef",
    "ChatModelSpec",
    "ContractError",
    "DatasetSpec",
    "DeploymentContract",
    "EmbeddingModelSpec",
    "ExperimentSpec",
    "Lease",
    "MemorySpec",
    "MethodManifest",
    "PromptSpec",
    "ProtocolSpec",
    "ProviderPolicy",
    "RuntimeProfile",
    "RuntimeStateSnapshot",
    "StageResult",
    "StageState",
    "StageStatus",
    "TokenLimit",
    "canonical_json_bytes",
    "canonical_sha256",
]
