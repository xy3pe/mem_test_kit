"""Canonical benchmark contracts for multi-dataset evaluation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .specs import ArtifactRef, ContractError


_PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class TaskFamily(str, Enum):
    SINGLE_FACT_RECALL = "single_fact_recall"
    MULTI_FACT_SYNTHESIS = "multi_fact_synthesis"
    INFERENTIAL_REASONING = "inferential_reasoning"
    TEMPORAL_REASONING = "temporal_reasoning"
    KNOWLEDGE_UPDATE = "knowledge_update"
    PREFERENCE_PERSONALIZATION = "preference_personalization"
    OWNERSHIP_ATTRIBUTION = "ownership_attribution"
    ABSTENTION = "abstention"
    CONTRADICTION_RESOLUTION = "contradiction_resolution"
    FORGET_COMPLIANCE = "forget_compliance"
    SENSITIVE_PROTECTION = "sensitive_protection"
    INSTRUCTION_COMPLIANCE = "instruction_compliance"
    SUMMARIZATION = "summarization"


class ResponseContract(str, Enum):
    OPEN_ENDED = "open_ended"
    MCQ4 = "mcq4"
    LIST = "list"
    COUNT = "count"
    ORDERING = "ordering"
    CLARIFICATION = "clarification"
    ABSTENTION = "abstention"
    SUMMARY = "summary"


def _text(value: Any, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be a non-empty string")


def _optional_text(value: Any, name: str) -> None:
    if value is not None and not isinstance(value, str):
        raise ContractError(f"{name} must be a string or None")


def _mapping(value: Any, name: str) -> None:
    if not isinstance(value, Mapping):
        raise ContractError(f"{name} must be a mapping")
    if any(not isinstance(key, str) for key in value):
        raise ContractError(f"{name} keys must be strings")


@dataclass(frozen=True)
class ContextProfile:
    profile_id: str
    source_variant: str
    token_budget: int | None
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.profile_id, str) or not _PROFILE_ID.fullmatch(
            self.profile_id
        ):
            raise ContractError(
                "context profile_id must match lower-case [a-z0-9_-]+"
            )
        _text(self.source_variant, "context source_variant")
        if self.token_budget is not None and (
            not isinstance(self.token_budget, int)
            or isinstance(self.token_budget, bool)
            or self.token_budget <= 0
        ):
            raise ContractError("context token_budget must be a positive integer or None")
        _optional_text(self.description, "context description")


@dataclass(frozen=True)
class HistoryEvent:
    event_id: str
    turn_id: str
    session_id: str
    role: str
    content: str
    timestamp: str | None = None
    assets: tuple[ArtifactRef, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _text(self.event_id, "event_id")
        _text(self.turn_id, "turn_id")
        _text(self.session_id, "session_id")
        _text(self.role, "event role")
        _text(self.content, "event content")
        _optional_text(self.timestamp, "event timestamp")
        if any(not isinstance(item, ArtifactRef) for item in self.assets):
            raise ContractError("event assets must be ArtifactRef values")
        _mapping(self.metadata, "event metadata")


@dataclass(frozen=True)
class HistoryCase:
    history_id: str
    dataset_id: str
    source_version: str
    context_profile_id: str
    scope_org: str
    scope_user: str
    events: tuple[HistoryEvent, ...]
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for value, name in (
            (self.history_id, "history_id"),
            (self.dataset_id, "dataset_id"),
            (self.source_version, "source_version"),
            (self.context_profile_id, "context_profile_id"),
            (self.scope_org, "scope_org"),
            (self.scope_user, "scope_user"),
        ):
            _text(value, name)
        if not self.events:
            raise ContractError("history must contain at least one event")
        event_ids = [event.event_id for event in self.events]
        if len(event_ids) != len(set(event_ids)):
            raise ContractError("history event ids must be unique")
        _mapping(self.metadata, "history metadata")

    @property
    def event_ids(self) -> frozenset[str]:
        return frozenset(event.event_id for event in self.events)


@dataclass(frozen=True)
class EvaluationSpec:
    profile_id: str
    qa_prompt_profile_id: str
    reference_answers: tuple[str, ...] = ()
    rubric_items: tuple[str, ...] = ()
    answer_options: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _text(self.profile_id, "evaluation profile_id")
        _text(self.qa_prompt_profile_id, "evaluation qa_prompt_profile_id")
        for values, name in (
            (self.reference_answers, "evaluation reference_answers"),
            (self.rubric_items, "evaluation rubric_items"),
            (self.answer_options, "evaluation answer_options"),
        ):
            if any(not isinstance(item, str) or not item for item in values):
                raise ContractError(f"{name} must contain non-empty strings")
            if len(values) != len(set(values)):
                raise ContractError(f"{name} must not contain duplicates")
        _mapping(self.metadata, "evaluation metadata")

    @property
    def primary_reference_answer(self) -> str:
        return self.reference_answers[0] if self.reference_answers else ""


@dataclass(frozen=True)
class QueryCase:
    query_id: str
    history_id: str
    question: str
    canonical_family: TaskFamily
    raw_family: str
    response_contract: ResponseContract = ResponseContract.OPEN_ENDED
    question_time: str | None = None
    evaluation: EvaluationSpec = EvaluationSpec(
        profile_id="unset",
        qa_prompt_profile_id="unset",
    )
    evidence_event_ids: tuple[str, ...] = ()
    answer_session_ids: tuple[str, ...] = ()
    tags: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for value, name in (
            (self.query_id, "query_id"),
            (self.history_id, "history_id"),
            (self.question, "question"),
            (self.raw_family, "raw_family"),
        ):
            _text(value, name)
        if not isinstance(self.canonical_family, TaskFamily):
            raise ContractError("canonical_family must be TaskFamily")
        if not isinstance(self.response_contract, ResponseContract):
            raise ContractError("response_contract must be ResponseContract")
        _optional_text(self.question_time, "question_time")
        if not isinstance(self.evaluation, EvaluationSpec):
            raise ContractError("evaluation must be EvaluationSpec")
        for values, name in (
            (self.evidence_event_ids, "evidence_event_ids"),
            (self.answer_session_ids, "answer_session_ids"),
        ):
            if any(not isinstance(item, str) or not item for item in values):
                raise ContractError(f"{name} must contain non-empty strings")
            if len(values) != len(set(values)):
                raise ContractError(f"{name} must not contain duplicates")
        _mapping(self.tags, "query tags")
        _mapping(self.metadata, "query metadata")


@dataclass(frozen=True)
class BenchmarkBundle:
    source_id: str
    source_version: str
    mapping_version: str
    context_profile: ContextProfile
    histories: tuple[HistoryCase, ...]
    queries: tuple[QueryCase, ...]

    def __post_init__(self) -> None:
        _text(self.source_id, "source_id")
        _text(self.source_version, "source_version")
        _text(self.mapping_version, "mapping_version")
        if not isinstance(self.context_profile, ContextProfile):
            raise ContractError("context_profile must be ContextProfile")
        history_ids = [history.history_id for history in self.histories]
        query_ids = [query.query_id for query in self.queries]
        if len(history_ids) != len(set(history_ids)):
            raise ContractError("bundle history ids must be unique")
        if len(query_ids) != len(set(query_ids)):
            raise ContractError("bundle query ids must be unique")
        known = set(history_ids)
        if any(query.history_id not in known for query in self.queries):
            raise ContractError("bundle query references an unknown history")
        if any(
            history.context_profile_id != self.context_profile.profile_id
            for history in self.histories
        ):
            raise ContractError("history context profile must match bundle profile")


@dataclass(frozen=True)
class SelectionDiagnostics:
    requested_query_count_by_family: Mapping[str, int]
    eligible_query_count_by_family: Mapping[str, int]
    actual_query_count_by_family: Mapping[str, int]
    candidate_history_count_by_family: Mapping[str, int]
    selected_history_count_by_family: Mapping[str, int]
    selected_history_count: int
    history_reuse_count: int
    sampling_algorithm_version: str
    mapping_version: str
    context_profile_id: str
    random_tie_break_digest: str
    capacity_failures: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for value in (
            self.requested_query_count_by_family,
            self.eligible_query_count_by_family,
            self.actual_query_count_by_family,
            self.candidate_history_count_by_family,
            self.selected_history_count_by_family,
        ):
            _mapping(value, "selection count mapping")
            if any(not isinstance(item, int) or item < 0 for item in value.values()):
                raise ContractError("selection counts must be non-negative integers")
        for value, name in (
            (self.selected_history_count, "selected_history_count"),
            (self.history_reuse_count, "history_reuse_count"),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ContractError(f"{name} must be a non-negative integer")
        for value, name in (
            (self.sampling_algorithm_version, "sampling_algorithm_version"),
            (self.mapping_version, "mapping_version"),
            (self.context_profile_id, "context_profile_id"),
            (self.random_tie_break_digest, "random_tie_break_digest"),
        ):
            _text(value, name)
        if any(not isinstance(item, str) or not item for item in self.capacity_failures):
            raise ContractError("capacity_failures must contain non-empty strings")


@dataclass(frozen=True)
class SelectedBenchmarkBundle:
    source_id: str
    source_version: str
    mapping_version: str
    context_profile: ContextProfile
    sampling_algorithm_version: str
    histories: tuple[HistoryCase, ...]
    queries: tuple[QueryCase, ...]
    diagnostics: SelectionDiagnostics

    def __post_init__(self) -> None:
        BenchmarkBundle(
            source_id=self.source_id,
            source_version=self.source_version,
            mapping_version=self.mapping_version,
            context_profile=self.context_profile,
            histories=self.histories,
            queries=self.queries,
        )
        _text(self.sampling_algorithm_version, "sampling_algorithm_version")
        if not isinstance(self.diagnostics, SelectionDiagnostics):
            raise ContractError("diagnostics must be SelectionDiagnostics")
        if self.diagnostics.context_profile_id != self.context_profile.profile_id:
            raise ContractError("diagnostics context profile differs from bundle")
        if self.diagnostics.mapping_version != self.mapping_version:
            raise ContractError("diagnostics mapping version differs from bundle")
        if self.diagnostics.sampling_algorithm_version != self.sampling_algorithm_version:
            raise ContractError("diagnostics sampling version differs from bundle")


__all__ = [
    "BenchmarkBundle",
    "ContextProfile",
    "EvaluationSpec",
    "HistoryCase",
    "HistoryEvent",
    "QueryCase",
    "ResponseContract",
    "SelectedBenchmarkBundle",
    "SelectionDiagnostics",
    "TaskFamily",
]
