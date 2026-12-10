"""Pure dependency-free dataset seed, query, outcome, and metric contracts.

Replaces the legacy ``template/evaluation/core/types.py`` without importing any
SUT library (such as ``jiuwen_memory``).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class DisclosureLevel(str, Enum):
    """Memory retrieval disclosure granularity."""

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"


@dataclass(frozen=True)
class DatasetScope:
    """Pure scope descriptor for seed/query isolation without SUT runtime dependencies."""

    org: str
    user: str = ""
    agent: str = ""
    session: str = ""
    space: str = ""


@dataclass
class MemorySeed:
    """One corpus seed item with stable logical key and isolation scope."""

    key: str
    content: str
    scope: DatasetScope
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)
    occurred_at: datetime | None = None
    source_session_id: str = ""
    answer_session_ids: tuple[str, ...] = ()
    question_type: str = ""


@dataclass
class DatasetQueryCase:
    """One seed-based query case with IR relevance keys and QA reference answer."""

    query_id: str
    text: str
    scope: DatasetScope
    relevant_keys: set[str] = field(default_factory=set)
    relevant_source_keys: dict[str, set[str]] = field(default_factory=dict)
    expected_answer: str = ""
    filters: list[Any] = field(default_factory=list)
    as_of: datetime | None = None
    top_k: int = 10
    disclosure: DisclosureLevel = DisclosureLevel.L0
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass
class CaseOutcome:
    """Raw observation for one evaluated query, consumed by metrics without scoring logic."""

    query_id: str
    query_text: str
    ranked_unit_ids: list[str]
    relevant_unit_ids: set[str]
    contents: list[str]
    context_dates: list[str]
    trajectory: list[Any]
    context_message_dates: list[str] = field(default_factory=list)
    context_event_dates: list[str] = field(default_factory=list)
    context_session_ids: list[list[str]] = field(default_factory=list)
    memory_retrieval_e2e_wall_ms: float = 0.0
    storage_recall_wall_ms: float = 0.0
    expected_answer: str = ""
    metadata: dict[str, str] = field(default_factory=dict)
    relevant_key_unit_ids: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class MetricResult:
    """Single aggregated metric value plus optional breakdown details."""

    name: str
    value: float
    detail: dict[str, float] = field(default_factory=dict)


@dataclass
class RunResult:
    """Complete evaluation run output: aggregated metrics, per-case outcomes, and summary."""

    dataset: str
    n_queries: int
    metrics: list[MetricResult] = field(default_factory=list)
    per_case: list[CaseOutcome] = field(default_factory=list)
    config_summary: dict[str, str] = field(default_factory=dict)


class Dataset(ABC):
    """Dataset adapter contract yielding corpus seeds and query cases."""

    name: str = "dataset"

    @abstractmethod
    def seeds(self) -> Sequence[MemorySeed]:
        """Return all corpus seeds to ingest."""

    @abstractmethod
    def queries(self) -> Sequence[DatasetQueryCase]:
        """Return all query cases with evaluation annotations."""


__all__ = [
    "CaseOutcome",
    "Dataset",
    "DatasetQueryCase",
    "DatasetScope",
    "DisclosureLevel",
    "MemorySeed",
    "MetricResult",
    "RunResult",
]
