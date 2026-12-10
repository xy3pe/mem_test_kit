"""Persistent observation records emitted by memory-system adapters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mem_eval.common.contracts.serialization import (
    ContractError,
    require_nonnegative_int,
    require_text,
)

_REQUIRED_TEXT_FIELDS = (
    "observation_id",
    "observed_at",
    "run_id",
    "sut_kind",
    "history_id",
    "store_id",
    "stage_execution_id",
    "operation_id",
    "task_id",
    "span_id",
    "trigger_phase",
    "work_kind",
    "state",
    "clock_domain",
    "usage_status",
)


@dataclass(frozen=True)
class SUTObservation:
    observation_id: str
    sequence: int
    observed_at: str
    run_id: str
    sut_kind: str
    history_id: str
    store_id: str
    store_attempt: int
    stage_execution_id: str
    operation_id: str
    task_id: str
    parent_task_id: str | None
    span_id: str
    parent_span_id: str | None
    query_id: str | None
    retrieval_execution_id: str | None
    trigger_phase: str
    work_kind: str
    state: str
    duration_ms: float | None
    clock_domain: str
    usage_status: str
    usage: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in _REQUIRED_TEXT_FIELDS:
            require_text(getattr(self, name), name)
        require_nonnegative_int(self.sequence, "sequence")
        require_nonnegative_int(self.store_attempt, "store_attempt")
        if self.trigger_phase not in {"build", "retrieval"}:
            raise ContractError("invalid observation trigger phase")
        if self.duration_ms is not None and (
            not isinstance(self.duration_ms, (int, float)) or self.duration_ms < 0
        ):
            raise ContractError("observation duration must be non-negative or None")


__all__ = ["SUTObservation"]
