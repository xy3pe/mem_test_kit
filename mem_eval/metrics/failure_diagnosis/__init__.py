"""Deterministic per-question evidence matching and root-cause failure diagnosis."""

from __future__ import annotations

from mem_eval.metrics.failure_diagnosis.diagnoser import (
    DiagnosisInput,
    diagnose_question,
    summarize_failure_diagnoses,
)
from mem_eval.metrics.failure_diagnosis.extractors import (
    ContextNormalizeOptions,
    extract_gold_events,
    extract_history_build_index,
    normalize_agent_memory_contexts,
    normalize_competitor_contexts,
)
from mem_eval.metrics.failure_diagnosis.taxonomy import (
    FAILURE_DISPLAY_ORDER,
    FAILURE_TAXONOMY,
    answer_contains_reference,
    failure_label,
    failure_tone,
    has_date_in_text,
    is_failed_or_imperfect,
    is_temporal_question,
    text_matches_gold,
)

__all__ = [
    "FAILURE_DISPLAY_ORDER",
    "FAILURE_TAXONOMY",
    "ContextNormalizeOptions",
    "DiagnosisInput",
    "answer_contains_reference",
    "diagnose_question",
    "extract_gold_events",
    "extract_history_build_index",
    "failure_label",
    "failure_tone",
    "has_date_in_text",
    "is_failed_or_imperfect",
    "is_temporal_question",
    "normalize_agent_memory_contexts",
    "normalize_competitor_contexts",
    "summarize_failure_diagnoses",
    "text_matches_gold",
]
