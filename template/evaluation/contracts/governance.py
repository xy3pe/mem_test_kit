"""Turn checkpoint, content-policy, and cleaned-bundle contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .benchmark import SelectedBenchmarkBundle
from .specs import ContractError, canonical_sha256


_SHA256_LENGTH = 64


def _require_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be a non-empty string")


def _require_sha256(value: str, name: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != _SHA256_LENGTH
        or value.lower() != value
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ContractError(f"{name} must be a lowercase SHA-256")


def _query_ids(values: tuple[str, ...], name: str) -> None:
    if any(not isinstance(value, str) or not value for value in values):
        raise ContractError(f"{name} must contain non-empty strings")
    if len(values) != len(set(values)):
        raise ContractError(f"{name} must not contain duplicates")


@dataclass(frozen=True)
class TurnCheckpointKey:
    turn_id: str
    method_fingerprint: str
    memory_store_id: str
    stage_input_hash: str

    def __post_init__(self) -> None:
        _require_text(self.turn_id, "turn checkpoint turn_id")
        _require_text(self.memory_store_id, "turn checkpoint memory_store_id")
        _require_sha256(self.method_fingerprint, "turn checkpoint method_fingerprint")
        _require_sha256(self.stage_input_hash, "turn checkpoint stage_input_hash")

    @property
    def checkpoint_id(self) -> str:
        return canonical_sha256(
            {
                "schema_version": 1,
                "turn_id": self.turn_id,
                "method_fingerprint": self.method_fingerprint,
                "memory_store_id": self.memory_store_id,
                "stage_input_hash": self.stage_input_hash,
            }
        )


class TurnCheckpointStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class TurnCheckpoint:
    key: TurnCheckpointKey
    status: TurnCheckpointStatus
    updated_at: str
    session_id: str = ""
    affected_query_ids: tuple[str, ...] = ()
    error_class: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, TurnCheckpointKey):
            raise ContractError("turn checkpoint key must be TurnCheckpointKey")
        if not isinstance(self.status, TurnCheckpointStatus):
            raise ContractError("turn checkpoint status must be TurnCheckpointStatus")
        _require_text(self.updated_at, "turn checkpoint updated_at")
        if not isinstance(self.session_id, str):
            raise ContractError("turn checkpoint session_id must be a string")
        _query_ids(self.affected_query_ids, "turn checkpoint affected_query_ids")
        if not isinstance(self.error_class, str):
            raise ContractError("turn checkpoint error_class must be a string")


class ContentPolicyAttribution(str, Enum):
    EXACT = "exact"
    CONTEXT_CANDIDATES = "context_candidates"
    SAMPLE_ONLY = "sample_only"


@dataclass(frozen=True)
class ContentPolicyIncident:
    incident_id: str
    dataset_id: str
    history_id: str
    stage: str
    attribution: ContentPolicyAttribution
    session_id: str = ""
    turn_id: str = ""
    query_id: str = ""
    affected_query_ids: tuple[str, ...] = ()
    reason: str = ""

    def __post_init__(self) -> None:
        for value, name in (
            (self.incident_id, "incident_id"),
            (self.dataset_id, "incident dataset_id"),
            (self.history_id, "incident history_id"),
            (self.stage, "incident stage"),
        ):
            _require_text(value, name)
        if not isinstance(self.attribution, ContentPolicyAttribution):
            raise ContractError(
                "incident attribution must be ContentPolicyAttribution"
            )
        for value, name in (
            (self.session_id, "incident session_id"),
            (self.turn_id, "incident turn_id"),
            (self.query_id, "incident query_id"),
            (self.reason, "incident reason"),
        ):
            if not isinstance(value, str):
                raise ContractError(f"{name} must be a string")
        _query_ids(self.affected_query_ids, "incident affected_query_ids")
        if self.attribution is ContentPolicyAttribution.EXACT and not (
            self.session_id or self.turn_id
        ):
            raise ContractError("exact content-policy incident requires session_id or turn_id")


class GovernanceAction(str, Enum):
    EXCLUDE = "exclude"
    QUARANTINE = "quarantine"


@dataclass(frozen=True)
class GovernanceDecision:
    query_id: str
    action: GovernanceAction
    reason: str
    incident_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.query_id, "governance query_id")
        if not isinstance(self.action, GovernanceAction):
            raise ContractError("governance action must be GovernanceAction")
        _require_text(self.reason, "governance reason")
        if any(not isinstance(item, str) or not item for item in self.incident_ids):
            raise ContractError("governance incident_ids must contain non-empty strings")
        if len(self.incident_ids) != len(set(self.incident_ids)):
            raise ContractError("governance incident_ids must be unique")


@dataclass(frozen=True)
class CleanedBenchmarkBundle:
    bundle: SelectedBenchmarkBundle
    decisions: tuple[GovernanceDecision, ...]
    removed_turn_ids: tuple[str, ...]
    before_bundle_sha256: str
    after_bundle_sha256: str
    manifest: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.bundle, SelectedBenchmarkBundle):
            raise ContractError("cleaned bundle must contain SelectedBenchmarkBundle")
        if any(not isinstance(item, GovernanceDecision) for item in self.decisions):
            raise ContractError("cleaned decisions must be GovernanceDecision values")
        if any(not isinstance(item, str) or not item for item in self.removed_turn_ids):
            raise ContractError("removed_turn_ids must contain non-empty strings")
        if len(self.removed_turn_ids) != len(set(self.removed_turn_ids)):
            raise ContractError("removed_turn_ids must be unique")
        _require_sha256(self.before_bundle_sha256, "before_bundle_sha256")
        _require_sha256(self.after_bundle_sha256, "after_bundle_sha256")
        if not isinstance(self.manifest, Mapping):
            raise ContractError("cleaned manifest must be a mapping")


__all__ = [
    "CleanedBenchmarkBundle",
    "ContentPolicyAttribution",
    "ContentPolicyIncident",
    "GovernanceAction",
    "GovernanceDecision",
    "TurnCheckpoint",
    "TurnCheckpointKey",
    "TurnCheckpointStatus",
]
