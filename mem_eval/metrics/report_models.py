"""Data contracts and validation helpers for canonical multi-dataset evaluation reports."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mem_eval.common.contracts.benchmark import TaskFamily
from mem_eval.common.contracts.serialization import (
    ContractError,
    require_nonnegative_int,
    require_positive_int,
    require_text,
    require_unique_strings,
)

REPORT_SCHEMA_VERSION = 3
CANONICAL_CUTOFFS: tuple[int, ...] = (10, 20, 50, 100, 200)
_REPORT_STATUSES = frozenset({"succeeded", "failed", "blocked", "excluded", "quarantined"})
_COMPONENT_STATUSES = frozenset({"succeeded", "failed", "blocked", "unavailable", "skipped"})
_CACHE_STATUSES = frozenset({"hit", "miss", "bypass", "unknown"})
_PROVENANCE_STATUSES = frozenset({"supported", "unavailable", "partial"})


def _optional_unit_score(value: float | None, name: str) -> None:
    if value is None:
        return
    is_num = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not is_num or not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
        raise ContractError(f"{name} must be between zero and one or None")


def _optional_nonnegative_float(value: float | None, name: str) -> None:
    if value is None:
        return
    is_num = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not is_num or not math.isfinite(float(value)) or float(value) < 0.0:
        raise ContractError(f"{name} must be non-negative or None")


def _validate_returned_sessions(
    returned_session_ids: tuple[tuple[str, ...], ...],
    ranked_event_ids: tuple[str, ...],
) -> None:
    if any(
        not isinstance(sessions, tuple)
        or not sessions
        or any(not isinstance(item, str) or not item for item in sessions)
        for sessions in returned_session_ids
    ):
        raise ContractError("returned_session_ids must contain non-empty session tuples")
    if returned_session_ids and len(returned_session_ids) != len(ranked_event_ids):
        raise ContractError("returned_session_ids must align with ranked_event_ids")


def _validate_extra_metrics(metrics: Mapping[str, Any]) -> None:
    if not isinstance(metrics, Mapping) or any(
        not isinstance(key, str)
        or not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
        for key, value in metrics.items()
    ):
        raise ContractError("metrics must map names to finite numbers")


@dataclass(frozen=True)
class QueryEvaluation:
    """Validated per-(query, top_k) evaluation result for canonical report aggregation."""

    query_id: str
    source_id: str
    history_id: str
    canonical_family: TaskFamily
    raw_family: str
    protocol_id: str
    context_profile_id: str
    feature_arm: str
    top_k: int
    status: str = "succeeded"
    retrieval_status: str | None = None
    qa_status: str | None = None
    provenance_status: str = "supported"
    usage_observed: bool = False
    ranked_event_ids: tuple[str, ...] = ()
    relevant_event_ids: tuple[str, ...] = ()
    returned_session_ids: tuple[tuple[str, ...], ...] = ()
    events_by_item: tuple[tuple[str, ...], ...] | None = None
    sessions_by_item: tuple[tuple[str, ...], ...] | None = None
    gold_session_ids: tuple[str, ...] = ()
    answer_score: float | None = None
    judge_score: float | None = None
    judge_passed: bool | None = None
    primary_metric_name: str = ""
    primary_metric_value: float | None = None
    cache_status: str = "unknown"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    upstream_requests: int = 0
    latency_ms: float | None = None
    upstream_latency_ms: float | None = None
    metrics: Mapping[str, float] = field(default_factory=dict)

    def _validate_identity_and_status(self) -> None:
        for value, name in (
            (self.query_id, "evaluation query_id"),
            (self.source_id, "evaluation source_id"),
            (self.history_id, "evaluation history_id"),
            (self.raw_family, "evaluation raw_family"),
            (self.protocol_id, "evaluation protocol_id"),
            (self.context_profile_id, "evaluation context_profile_id"),
            (self.feature_arm, "evaluation feature_arm"),
        ):
            require_text(value, name)
        if not isinstance(self.canonical_family, TaskFamily):
            raise ContractError("evaluation canonical_family must be TaskFamily")
        require_positive_int(self.top_k, "evaluation top_k")
        if self.status not in _REPORT_STATUSES:
            raise ContractError(f"unknown evaluation status: {self.status}")
        for opt_status, name in (
            (self.retrieval_status, "retrieval_status"),
            (self.qa_status, "qa_status"),
        ):
            if opt_status is not None and opt_status not in _COMPONENT_STATUSES:
                raise ContractError(f"unknown {name}: {opt_status}")
        if self.provenance_status not in _PROVENANCE_STATUSES:
            raise ContractError(f"unknown provenance_status: {self.provenance_status}")
        if not isinstance(self.usage_observed, bool):
            raise ContractError("usage_observed must be boolean")

    def _validate_scores_and_usage(self) -> None:
        _optional_unit_score(self.answer_score, "answer_score")
        _optional_unit_score(self.judge_score, "judge_score")
        if self.judge_passed is not None and not isinstance(self.judge_passed, bool):
            raise ContractError("judge_passed must be boolean or None")
        if not isinstance(self.primary_metric_name, str):
            raise ContractError("primary_metric_name must be a string")
        _optional_unit_score(self.primary_metric_value, "primary_metric_value")
        if bool(self.primary_metric_name) != (self.primary_metric_value is not None):
            raise ContractError("primary metric name and value must be set together")
        if self.cache_status not in _CACHE_STATUSES:
            raise ContractError(f"unknown cache_status: {self.cache_status}")
        for value, name in (
            (self.prompt_tokens, "prompt_tokens"),
            (self.completion_tokens, "completion_tokens"),
            (self.upstream_requests, "upstream_requests"),
        ):
            require_nonnegative_int(value, name)
        if self.cache_status == "hit" and self.upstream_requests != 0:
            raise ContractError("cache hit evaluation cannot report upstream_requests")
        _optional_nonnegative_float(self.latency_ms, "latency_ms")
        _optional_nonnegative_float(self.upstream_latency_ms, "upstream_latency_ms")
        if self.cache_status == "hit" and self.upstream_latency_ms is not None:
            raise ContractError("cache hit evaluation cannot report upstream_latency_ms")

    def __post_init__(self) -> None:
        self._validate_identity_and_status()
        require_unique_strings(self.ranked_event_ids, "ranked_event_ids")
        require_unique_strings(self.relevant_event_ids, "relevant_event_ids")
        require_unique_strings(self.gold_session_ids, "gold_session_ids")
        _validate_returned_sessions(self.returned_session_ids, self.ranked_event_ids)
        self._validate_scores_and_usage()
        _validate_extra_metrics(self.metrics)

    @property
    def retrieval_succeeded(self) -> bool:
        return (self.retrieval_status or self.status) == "succeeded"

    @property
    def qa_succeeded(self) -> bool:
        return (self.qa_status or self.status) == "succeeded"


__all__ = [
    "CANONICAL_CUTOFFS",
    "REPORT_SCHEMA_VERSION",
    "QueryEvaluation",
]
