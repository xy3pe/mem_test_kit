"""Vendor-neutral contracts for comparable memory-system evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from .benchmark import HistoryEvent
from .specs import ContractError, _require_nonnegative_int, _require_sha256, _require_text


PROTOCOL = "mem2-sut-v1"
SUPPORTED_SUT_KINDS = frozenset({"jiuwen", "resurface", "mnemotree", "starwing"})


class ProvenanceStatus(str, Enum):
    SUPPORTED = "supported"
    UNAVAILABLE = "unavailable"


class BuildState(str, Enum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    COMPLETED = "completed"
    DEGRADED = "degraded"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


def _text_tuple(value: tuple[str, ...], name: str) -> None:
    if not isinstance(value, tuple) or any(not isinstance(item, str) or not item for item in value):
        raise ContractError(f"{name} must be a tuple of non-empty strings")
    if len(value) != len(set(value)):
        raise ContractError(f"{name} must not contain duplicates")


@dataclass(frozen=True)
class SUTSpec:
    kind: str
    repository: str
    commit: str
    adapter_contract: str = PROTOCOL
    semantic_config_sha256: str = "0" * 64

    def __post_init__(self) -> None:
        if self.kind not in SUPPORTED_SUT_KINDS:
            raise ContractError(f"unsupported SUT kind: {self.kind!r}")
        _require_text(self.repository, "SUT repository")
        if len(self.commit) < 7 or any(ch not in "0123456789abcdef" for ch in self.commit):
            raise ContractError("SUT commit must be a hexadecimal commit")
        if self.adapter_contract != PROTOCOL:
            raise ContractError("unsupported SUT adapter contract")
        _require_sha256(self.semantic_config_sha256, "semantic_config_sha256")


@dataclass(frozen=True)
class SUTScope:
    run_id: str
    history_id: str
    store_id: str
    store_attempt: int
    method_fingerprint: str
    deployment_id: str

    def __post_init__(self) -> None:
        for name in ("run_id", "history_id", "deployment_id"):
            _require_text(getattr(self, name), name)
        _require_sha256(self.store_id, "store_id")
        _require_sha256(self.method_fingerprint, "method_fingerprint")
        _require_nonnegative_int(self.store_attempt, "store_attempt")


@dataclass(frozen=True)
class AddRequest:
    scope: SUTScope
    request_id: str
    event: HistoryEvent
    history_payload_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.scope, SUTScope):
            raise ContractError("add request requires SUTScope")
        _require_text(self.request_id, "request_id")
        if not isinstance(self.event, HistoryEvent):
            raise ContractError("add request requires HistoryEvent")
        _require_sha256(self.history_payload_sha256, "history_payload_sha256")


@dataclass(frozen=True)
class IngestReceipt:
    request_id: str
    event_id: str
    payload_sha256: str
    accepted: bool
    operation_id: str
    state: str
    native_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchRequest:
    store_id: str
    query_id: str
    retrieval_execution_id: str
    question: str
    top_n: int
    question_time_ms: int | None = None

    def __post_init__(self) -> None:
        _require_sha256(self.store_id, "store_id")
        for name in ("query_id", "retrieval_execution_id", "question"):
            _require_text(getattr(self, name), name)
        _require_nonnegative_int(self.top_n, "top_n")
        if not 1 <= self.top_n <= 200:
            raise ContractError("top_n must be between 1 and 200")
        if self.question_time_ms is not None and (
            isinstance(self.question_time_ms, bool) or self.question_time_ms < 0
        ):
            raise ContractError("question_time_ms must be non-negative or None")


@dataclass(frozen=True)
class EvidenceItem:
    native_id: str
    content: str
    score: float | None
    source_event_ids: tuple[str, ...]
    source_session_ids: tuple[str, ...]
    provenance_status: ProvenanceStatus

    def __post_init__(self) -> None:
        _require_text(self.native_id, "native_id")
        if not isinstance(self.content, str):
            raise ContractError("evidence content must be a string")
        if self.score is not None and not isinstance(self.score, (int, float)):
            raise ContractError("evidence score must be numeric or None")
        _text_tuple(self.source_event_ids, "source_event_ids")
        _text_tuple(self.source_session_ids, "source_session_ids")
        if not isinstance(self.provenance_status, ProvenanceStatus):
            raise ContractError("invalid provenance status")
        if self.provenance_status is ProvenanceStatus.SUPPORTED and not self.source_event_ids:
            raise ContractError("supported provenance requires source event ids")


@dataclass(frozen=True)
class SearchResult:
    requested_top_n: int
    returned_count: int
    native_returned_count: int
    items: tuple[EvidenceItem, ...]
    shortfall_reason: str | None
    degraded: bool | None
    retrieval_wall_ms: float
    observation_watermark: int
    mutation_revision: int
    raw_response: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for value, name in (
            (self.requested_top_n, "requested_top_n"),
            (self.returned_count, "returned_count"),
            (self.native_returned_count, "native_returned_count"),
            (self.observation_watermark, "observation_watermark"),
            (self.mutation_revision, "mutation_revision"),
        ):
            _require_nonnegative_int(value, name)
        if self.returned_count != len(self.items):
            raise ContractError("returned_count must match items")
        if self.returned_count > self.requested_top_n:
            raise ContractError("search returned more than requested")
        if not isinstance(self.retrieval_wall_ms, (int, float)) or self.retrieval_wall_ms < 0:
            raise ContractError("retrieval_wall_ms must be non-negative")


@dataclass(frozen=True)
class StoreStatus:
    store_id: str
    input_closed: bool
    accepted_events: int
    completed_operations: int
    pending_tasks: int
    running_tasks: int
    failed_tasks: int
    build_state: BuildState
    completion_semantics: str
    degraded: bool
    observation_complete: bool
    observation_watermark: int
    manifest_sha256: str | None = None

    @property
    def terminal(self) -> bool:
        return self.build_state in {
            BuildState.COMPLETED,
            BuildState.DEGRADED,
            BuildState.FAILED,
        } and not self.running_tasks and not self.pending_tasks


__all__ = [
    "AddRequest",
    "BuildState",
    "EvidenceItem",
    "IngestReceipt",
    "PROTOCOL",
    "ProvenanceStatus",
    "SUPPORTED_SUT_KINDS",
    "SUTScope",
    "SUTSpec",
    "SearchRequest",
    "SearchResult",
    "StoreStatus",
]
