"""Core dataclasses and constants for single-subject daily evaluation reports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mem_eval_workbench.reporting.config_view import CONFIG_FILENAME

DAILY_REPORT_KIND = "daily_subject_evaluation_report"

STAGE_TO_PHASE: dict[str, str] = {
    "extract": "history_build",
    "dedup.single": "history_build",
    "dedup.batch": "history_build",
    "merge": "history_build",
    "query_rewrite": "retrieval",
    "answer": "answer",
    "judge": "judge",
}

FINE_STAGES: tuple[str, ...] = (
    "extract",
    "dedup.single",
    "dedup.batch",
    "merge",
    "query_rewrite",
    "answer",
    "judge",
    "embedding",
)

REPORT_FILENAMES: tuple[str, ...] = (
    "daily_eval_report.json",
    "daily_eval_report.md",
    "daily_eval_report.html",
    CONFIG_FILENAME,
)


@dataclass(frozen=True)
class HistoryInfo:
    """Metadata and write-latency timings for one evaluated conversation history."""

    history_id: str
    source_id: str
    event_count: int
    build_seconds: float | None = None
    status: str = "unknown"
    turn_ack_ms: tuple[float, ...] = ()
    turn_ready_ms: tuple[float, ...] = ()
    deferred_build_wall_ms: float | None = None
    has_queued_state: bool = False
    write_granularity: str = "turn"
    write_reused: bool = False


@dataclass(frozen=True)
class QuestionInfo:
    """Canonical question metadata and gold evidence for one evaluated query."""

    query_id: str
    source_id: str
    history_id: str
    canonical_family: str = ""
    raw_family: str = ""
    question: str = ""
    question_time: str = ""
    reference_answers: tuple[str, ...] = ()
    rubric_items: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    evidence_event_ids: tuple[str, ...] = ()
    answer_session_ids: tuple[str, ...] = ()
    gold_events: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class CutoffOutcome:
    """Evaluation outcome for one ``(query_id, top_k)`` cutoff."""

    query_id: str
    source_id: str
    history_id: str
    top_k: int
    status: str
    metric_name: str = ""
    score: float | None = None
    passed: bool | None = None
    actual_k: int | None = None
    model_answer: str = ""
    judge_rationale: str = ""
    error: str | None = None
    retrieval_seconds: float | None = None
    answer_seconds: float | None = None
    judge_seconds: float | None = None
    retrieved_contexts: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class TelemetryEvent:
    """Normalized model/embedding cache & usage telemetry record."""

    stage: str
    phase: str
    source_id: str
    history_id: str | None = None
    query_id: str | None = None
    top_k: int | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SubjectRunData:
    """Complete collected inputs required to build one single-subject daily report."""

    subject: Mapping[str, Any]
    config_group: Mapping[str, Any]
    selection: Mapping[str, Any]
    run_id: str
    run_date: str
    started_at: str | None
    finished_at: str | None
    total_wall_seconds: float | None
    cutoffs: tuple[int, ...]
    primary_cutoff: int
    histories: tuple[HistoryInfo, ...]
    questions: tuple[QuestionInfo, ...]
    outcomes: tuple[CutoffOutcome, ...]
    events: tuple[TelemetryEvent, ...]
    history_build_indexes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


__all__ = [
    "DAILY_REPORT_KIND",
    "FINE_STAGES",
    "REPORT_FILENAMES",
    "STAGE_TO_PHASE",
    "CutoffOutcome",
    "HistoryInfo",
    "QuestionInfo",
    "SubjectRunData",
    "TelemetryEvent",
]
