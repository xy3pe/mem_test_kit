"""Fixed-format single-subject daily evaluation report generator.

Produces one self-contained report (JSON + Markdown + HTML) per test subject
per test run with six fixed sections:
  1. Test Subject (Agent Memory / Competitor)
  2. Config Group
  3. Per-Question Results & Overall Accuracy
  4. Per-Question Token Usage (by Stage)
  5. Per-Question Execution Duration (by Stage)
  6. LLM Cache & Embedding Cache Hit Rate Statistics
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from failure_diagnosis import (
    diagnose_question,
    extract_gold_events,
    extract_history_build_index,
    failure_tone,
    normalize_agent_memory_contexts,
    normalize_competitor_contexts,
    summarize_failure_diagnoses,
)
from latency_stats import (
    HISTORY_LENGTH_BUCKETS,
    classify_write_history,
    compute_distribution,
    history_length_bucket,
    is_finite_number,
)
from report_theme import (
    DAILY_QUESTION_LAYOUT,
    DATASET_LABELS,
    REPORT_THEME_CSS,
    TASK_FAMILY_LABELS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_stacked_bar_html,
    render_topbar_html,
    sanitize_json_value,
)
from report_config import CONFIG_FILENAME, render_report_config

DAILY_REPORT_SCHEMA_VERSION = 1
DAILY_REPORT_KIND = "daily_subject_evaluation_report"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

STAGE_TO_PHASE = {
    "extract": "history_build",
    "dedup.single": "history_build",
    "dedup.batch": "history_build",
    "merge": "history_build",
    "query_rewrite": "retrieval",
    "answer": "answer",
    "judge": "judge",
}

FINE_STAGES = (
    "extract",
    "dedup.single",
    "dedup.batch",
    "merge",
    "query_rewrite",
    "answer",
    "judge",
    "embedding",
)

REPORT_FILENAMES = (
    "daily_eval_report.json",
    "daily_eval_report.md",
    "daily_eval_report.html",
    CONFIG_FILENAME,
)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _safe_read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _normalize_run_date(raw: Any, fallback: str) -> str:
    text = str(raw or "").strip()
    if len(text) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    return fallback


def _iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                yield item


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(raw_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _redact_public_text(value: str | None) -> str:
    if not value:
        return ""
    text = re.sub(r"(?i)api_key:\s*[^ .\n]+", "API key", str(value))
    text = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "[redacted]", text)
    text = re.sub(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", "•••-••-••••", text)
    return text


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _round_opt(value: float | None, digits: int = 4) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    val = float(value)
    if not math.isfinite(val):
        return None
    return round(val, digits)


def _percentile_summary(values: Sequence[float]) -> dict[str, float | int | None]:
    return compute_distribution(values, digits=4)


def _rate(hits: int, lookups: int) -> tuple[float | None, float | None]:
    if lookups <= 0:
        return None, None
    ratio = hits / lookups
    return round(ratio, 6), round(ratio * 100.0, 2)


def _empty_token_bucket() -> dict[str, int]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "logical_prompt_tokens": 0,
        "logical_completion_tokens": 0,
        "logical_total_tokens": 0,
        "embedding_tokens": 0,
        "upstream_requests": 0,
        "requests": 0,
    }


def _empty_llm_cache_bucket() -> dict[str, int]:
    return {
        "requests": 0,
        "lookups": 0,
        "hits": 0,
        "misses": 0,
        "bypass": 0,
        "upstream_requests": 0,
        "saved_requests": 0,
        "saved_tokens": 0,
        "errors": 0,
    }


def _empty_embed_cache_bucket() -> dict[str, int]:
    return {
        "requests": 0,
        "batch_lookups": 0,
        "fully_cached_batches": 0,
        "partially_cached_batches": 0,
        "item_lookups": 0,
        "item_hits": 0,
        "item_misses": 0,
        "item_bypass": 0,
        "upstream_requests": 0,
        "upstream_items": 0,
        "saved_items": 0,
        "embedding_tokens": 0,
        "errors": 0,
    }


def _finalize_llm_cache(bucket: Mapping[str, int]) -> dict[str, Any]:
    hit_rate, hit_pct = _rate(bucket["hits"], bucket["lookups"])
    return {
        **bucket,
        "hit_rate": hit_rate,
        "hit_rate_percent": hit_pct,
    }


def _finalize_embed_cache(bucket: Mapping[str, int]) -> dict[str, Any]:
    item_rate, item_pct = _rate(bucket["item_hits"], bucket["item_lookups"])
    batch_rate, batch_pct = _rate(
        bucket["fully_cached_batches"], bucket["batch_lookups"]
    )
    return {
        **bucket,
        "item_hit_rate": item_rate,
        "item_hit_rate_percent": item_pct,
        "batch_full_hit_rate": batch_rate,
        "batch_full_hit_rate_percent": batch_pct,
    }


def _accumulate_event_into_token_bucket(
    bucket: dict[str, int], event: Mapping[str, Any]
) -> None:
    stage = str(event.get("stage", ""))
    bucket["requests"] += 1
    upstream = int(event.get("upstream", 0) or 0)
    bucket["upstream_requests"] += upstream
    usage = event.get("usage") if isinstance(event.get("usage"), Mapping) else {}
    cached_usage = (
        event.get("cached_usage")
        if isinstance(event.get("cached_usage"), Mapping)
        else {}
    )
    if stage == "embedding":
        if upstream:
            bucket["embedding_tokens"] += int(
                usage.get("total_tokens", 0) or usage.get("prompt_tokens", 0) or 0
            )
        return
    if upstream:
        p = int(usage.get("prompt_tokens", 0) or 0)
        c = int(usage.get("completion_tokens", 0) or 0)
        t = int(usage.get("total_tokens", 0) or (p + c))
        bucket["prompt_tokens"] += p
        bucket["completion_tokens"] += c
        bucket["total_tokens"] += t
        bucket["logical_prompt_tokens"] += p
        bucket["logical_completion_tokens"] += c
        bucket["logical_total_tokens"] += t
    elif cached_usage:
        p = int(cached_usage.get("prompt_tokens", 0) or 0)
        c = int(cached_usage.get("completion_tokens", 0) or 0)
        t = int(cached_usage.get("total_tokens", 0) or (p + c))
        bucket["logical_prompt_tokens"] += p
        bucket["logical_completion_tokens"] += c
        bucket["logical_total_tokens"] += t


def _accumulate_llm_cache(bucket: dict[str, int], event: Mapping[str, Any]) -> None:
    lookups = int(event.get("lookups", 0) or 0)
    hits = int(event.get("hits", 0) or 0)
    misses = int(event.get("misses", max(0, lookups - hits)) or 0)
    bypass = int(event.get("bypass", 1 if lookups == 0 else 0) or 0)
    upstream = int(event.get("upstream", 0) or 0)
    bucket["requests"] += 1
    bucket["lookups"] += lookups
    bucket["hits"] += hits
    bucket["misses"] += misses
    bucket["bypass"] += bypass
    bucket["upstream_requests"] += upstream
    bucket["saved_requests"] += hits
    if hits > 0:
        cached_usage = (
            event.get("cached_usage")
            if isinstance(event.get("cached_usage"), Mapping)
            else {}
        )
        p = int(cached_usage.get("prompt_tokens", 0) or 0)
        c = int(cached_usage.get("completion_tokens", 0) or 0)
        t = int(cached_usage.get("total_tokens", 0) or (p + c))
        bucket["saved_tokens"] += t
    if event.get("status") != 200:
        bucket["errors"] += 1


def _accumulate_embed_cache(bucket: dict[str, int], event: Mapping[str, Any]) -> None:
    lookups = int(event.get("lookups", 0) or 0)
    hits = int(event.get("hits", 0) or 0)
    misses = int(event.get("misses", max(0, lookups - hits)) or 0)
    bypass = int(event.get("bypass", 0) or 0)
    upstream = int(event.get("upstream", 0) or 0)
    upstream_items = int(event.get("upstream_items", misses + bypass) or 0)
    status = event.get("status")
    bucket["requests"] += 1
    if lookups > 0:
        bucket["batch_lookups"] += 1
        if hits == lookups and status == 200:
            bucket["fully_cached_batches"] += 1
        elif 0 < hits < lookups:
            bucket["partially_cached_batches"] += 1
    bucket["item_lookups"] += lookups
    bucket["item_hits"] += hits
    bucket["item_misses"] += misses
    bucket["item_bypass"] += bypass
    bucket["upstream_requests"] += upstream
    bucket["upstream_items"] += upstream_items
    bucket["saved_items"] += hits
    usage = event.get("usage") if isinstance(event.get("usage"), Mapping) else {}
    if upstream:
        bucket["embedding_tokens"] += int(
            usage.get("total_tokens", 0) or usage.get("prompt_tokens", 0) or 0
        )
    if status != 200:
        bucket["errors"] += 1


@dataclass(frozen=True)
class HistoryInfo:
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
    stage: str
    phase: str  # history_build | retrieval | answer | judge
    source_id: str
    history_id: str | None = None
    query_id: str | None = None
    top_k: int | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SubjectRunData:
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


def _format_result_label(outcome: CutoffOutcome) -> str:
    if outcome.status != "succeeded":
        return f"未完成({outcome.status})"
    if outcome.passed is True:
        return "对"
    if outcome.passed is False:
        return "错"
    if outcome.score is not None:
        return f"{outcome.score:.3f}"
    return "—"


def _accuracy_summary_for_outcomes(
    outcomes: Sequence[CutoffOutcome],
    planned_count: int,
) -> dict[str, Any]:
    succeeded = [o for o in outcomes if o.status == "succeeded"]
    failed = [o for o in outcomes if o.status == "failed"]
    blocked = [o for o in outcomes if o.status == "blocked"]

    scored_values = [
        float(o.score) for o in succeeded
        if o.score is not None and math.isfinite(float(o.score))
    ]
    binary = [o for o in succeeded if o.passed is not None]
    binary_correct = sum(1 for o in binary if o.passed)
    continuous = [
        o for o in succeeded
        if o.passed is None and o.score is not None and math.isfinite(float(o.score))
    ]

    overall_mean = (sum(scored_values) / len(scored_values)) if scored_values else None
    overall_mean_planned = (
        (sum(scored_values) / planned_count) if planned_count > 0 else None
    )
    binary_acc = (binary_correct / len(binary)) if binary else None
    continuous_mean = (
        sum(float(o.score) for o in continuous) / len(continuous)
        if continuous
        else None
    )

    by_source: dict[str, list[CutoffOutcome]] = defaultdict(list)
    for item in outcomes:
        by_source[item.source_id].append(item)

    by_dataset = []
    for src in sorted(by_source):
        rows = by_source[src]
        valid = [
            r for r in rows
            if r.status == "succeeded" and r.score is not None and math.isfinite(float(r.score))
        ]
        metrics = sorted({r.metric_name for r in valid if r.metric_name})
        src_binary = [r for r in valid if r.passed is not None]
        src_pass = sum(1 for r in src_binary if r.passed) if src_binary else None
        by_dataset.append(
            {
                "source_id": src,
                "dataset_name": DATASET_LABELS.get(src, src),
                "metric_name": metrics[0] if len(metrics) == 1 else ", ".join(metrics),
                "planned_questions": len(rows),
                "succeeded_questions": len(valid),
                "binary_correct": src_pass,
                "binary_total": len(src_binary),
                "mean_score": _round_opt(
                    (sum(float(r.score) for r in valid) / len(valid))
                    if valid
                    else None,
                    6,
                ),
            }
        )

    return {
        "planned_questions": planned_count,
        "succeeded_questions": len(succeeded),
        "failed_questions": len(failed),
        "blocked_questions": len(blocked),
        "incomplete_questions": max(0, max(planned_count, len(outcomes)) - len(succeeded)),
        "overall_mean_score": _round_opt(overall_mean, 6),
        "overall_mean_score_percent": _round_opt(
            overall_mean * 100.0 if overall_mean is not None else None, 2
        ),
        "overall_mean_score_planned": _round_opt(overall_mean_planned, 6),
        "overall_mean_score_planned_percent": _round_opt(
            overall_mean_planned * 100.0 if overall_mean_planned is not None else None,
            2,
        ),
        "binary_correct": binary_correct,
        "binary_total": len(binary),
        "binary_accuracy": _round_opt(binary_acc, 6),
        "binary_accuracy_percent": _round_opt(
            binary_acc * 100.0 if binary_acc is not None else None, 2
        ),
        "continuous_count": len(continuous),
        "continuous_mean_score": _round_opt(continuous_mean, 6),
        "by_dataset": by_dataset,
    }


def build_daily_report(
    data: SubjectRunData,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build the canonical fixed-format 6-section daily report for one subject run."""
    now_iso = generated_at or datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")

    histories_by_id = {h.history_id: h for h in data.histories}
    questions_ordered = sorted(data.questions, key=lambda q: (q.source_id, q.query_id))
    questions_by_id = {q.query_id: q for q in questions_ordered}
    queries_per_history: Counter[str] = Counter(q.history_id for q in questions_ordered)

    cutoffs = tuple(sorted(set(data.cutoffs)))
    if not cutoffs:
        cutoffs = (50,)
    primary_cutoff = (
        data.primary_cutoff if data.primary_cutoff in cutoffs else cutoffs[-1]
    )

    outcomes_by_key: dict[tuple[str, int], CutoffOutcome] = {}
    for outcome in data.outcomes:
        outcomes_by_key[(outcome.query_id, outcome.top_k)] = outcome

    # Fill missing planned (query_id, cutoff) outcomes explicitly so no question disappears.
    full_outcomes: list[CutoffOutcome] = []
    for q in questions_ordered:
        for k in cutoffs:
            existing = outcomes_by_key.get((q.query_id, k))
            if existing is not None:
                full_outcomes.append(existing)
            else:
                full_outcomes.append(
                    CutoffOutcome(
                        query_id=q.query_id,
                        source_id=q.source_id,
                        history_id=q.history_id,
                        top_k=k,
                        status="missing",
                        error="missing outcome artifact",
                    )
                )

    # Section 3: Results & accuracy
    by_cutoff_summary = []
    for k in cutoffs:
        k_rows = [o for o in full_outcomes if o.top_k == k]
        by_cutoff_summary.append(
            {
                "top_k": k,
                **_accuracy_summary_for_outcomes(k_rows, len(questions_ordered)),
            }
        )
    primary_outcomes = [o for o in full_outcomes if o.top_k == primary_cutoff]
    overall_accuracy = {
        **_accuracy_summary_for_outcomes(primary_outcomes, len(questions_ordered)),
        "by_cutoff": by_cutoff_summary,
    }

    question_result_rows = []
    idx = 0
    for q in questions_ordered:
        hist_build_index = data.history_build_indexes.get(q.history_id)
        for k in cutoffs:
            idx += 1
            o = outcomes_by_key.get((q.query_id, k)) or CutoffOutcome(
                query_id=q.query_id,
                source_id=q.source_id,
                history_id=q.history_id,
                top_k=k,
                status="missing",
                error="missing outcome artifact",
            )
            redacted_q = _redact_public_text(q.question)
            redacted_refs = [_redact_public_text(a) for a in q.reference_answers]
            redacted_rubrics = [_redact_public_text(r) for r in q.rubric_items]
            redacted_ans = _redact_public_text(o.model_answer)
            redacted_judge = _redact_public_text(o.judge_rationale)
            redacted_err = _redact_public_text(o.error) if o.error else None
            evidence_check, diagnosis, compact_contexts = diagnose_question(
                status=o.status,
                passed=o.passed,
                score=o.score,
                error=redacted_err,
                top_k=k,
                canonical_family=q.canonical_family,
                raw_family=q.raw_family,
                question=redacted_q,
                reference_answers=redacted_refs,
                model_answer=redacted_ans,
                gold_events=q.gold_events,
                retrieved_contexts=o.retrieved_contexts,
                history_build_index=hist_build_index,
            )
            question_result_rows.append(
                {
                    "index": idx,
                    "source_id": q.source_id,
                    "dataset_name": DATASET_LABELS.get(q.source_id, q.source_id),
                    "query_id": q.query_id,
                    "history_id": q.history_id,
                    "canonical_family": q.canonical_family,
                    "raw_family": q.raw_family,
                    "top_k": k,
                    "is_primary_cutoff": k == primary_cutoff,
                    "status": o.status,
                    "metric_name": o.metric_name,
                    "score": _round_opt(o.score, 6),
                    "passed": o.passed,
                    "result_label": _format_result_label(o),
                    "actual_k": o.actual_k,
                    "question": redacted_q,
                    "question_time": q.question_time,
                    "reference_answers": redacted_refs,
                    "rubric_items": redacted_rubrics,
                    "model_answer": redacted_ans,
                    "judge_rationale": redacted_judge,
                    "error": redacted_err,
                    "diagnosis": diagnosis,
                    "evidence_check": evidence_check,
                    "retrieved_contexts": compact_contexts,
                }
            )
    failure_diagnosis_summary = summarize_failure_diagnoses(
        question_result_rows, primary_cutoff=primary_cutoff
    )

    # Section 4 & 6: Token consumption & Cache hit rates
    stage_totals: dict[str, dict[str, int]] = {
        "history_build": _empty_token_bucket(),
        "retrieval": _empty_token_bucket(),
        "answer": _empty_token_bucket(),
        "judge": _empty_token_bucket(),
    }
    fine_totals: dict[str, dict[str, int]] = {
        stage: _empty_token_bucket() for stage in FINE_STAGES
    }

    history_tokens: dict[str, dict[str, int]] = {
        hid: _empty_token_bucket() for hid in histories_by_id
    }
    query_retrieval_tokens: dict[str, dict[str, int]] = {
        qid: _empty_token_bucket() for qid in questions_by_id
    }
    query_cutoff_stage_tokens: dict[tuple[str, int | None, str], dict[str, int]] = (
        defaultdict(_empty_token_bucket)
    )
    query_cutoff_stage_wall_ms: dict[tuple[str, int | None, str], float] = defaultdict(
        float
    )

    def _empty_latency_telemetry() -> dict[str, Any]:
        return {
            "transport_wall_ms": 0.0,
            "upstream_http_ms": 0.0,
            "admission_wait_ms": 0.0,
            "has_wall_ms": False,
            "has_admission_field": False,
            "upstream_calls": 0,
            "lookups": 0,
            "hits": 0,
            "misses": 0,
        }

    def _accum_latency_telemetry(bucket: dict[str, Any], raw_ev: Mapping[str, Any]) -> None:
        wm = raw_ev.get("wall_ms")
        up = int(raw_ev.get("upstream", 0) or 0)
        if is_finite_number(wm):
            bucket["transport_wall_ms"] += max(0.0, float(wm))
            bucket["has_wall_ms"] = True
        adm = raw_ev.get("admission_wait_ms")
        if is_finite_number(adm):
            bucket["admission_wait_ms"] += max(0.0, float(adm))
            bucket["has_admission_field"] = True
        uhttp = raw_ev.get("upstream_http_ms")
        if is_finite_number(uhttp):
            bucket["upstream_http_ms"] += max(0.0, float(uhttp))
        elif up > 0 and is_finite_number(wm):
            # Legacy cache-events without upstream_http_ms fall back to transport wall_ms.
            bucket["upstream_http_ms"] += max(0.0, float(wm))
        bucket["upstream_calls"] += up
        bucket["lookups"] += int(raw_ev.get("lookups", 0) or 0)
        bucket["hits"] += int(raw_ev.get("hits", 0) or 0)
        bucket["misses"] += int(raw_ev.get("misses", 0) or 0)

    history_latency_telemetry: dict[str, dict[str, Any]] = defaultdict(
        _empty_latency_telemetry
    )
    query_cutoff_stage_telemetry: dict[tuple[str, int | None, str], dict[str, Any]] = (
        defaultdict(_empty_latency_telemetry)
    )

    llm_cache_total = _empty_llm_cache_bucket()
    llm_cache_by_stage: dict[str, dict[str, int]] = {
        stage: _empty_llm_cache_bucket()
        for stage in FINE_STAGES
        if stage != "embedding"
    }
    llm_cache_by_phase: dict[str, dict[str, int]] = {
        "history_build": _empty_llm_cache_bucket(),
        "query_eval": _empty_llm_cache_bucket(),
    }
    llm_cache_by_dataset: dict[str, dict[str, int]] = defaultdict(
        _empty_llm_cache_bucket
    )

    embed_cache_total = _empty_embed_cache_bucket()
    embed_cache_by_phase: dict[str, dict[str, int]] = {
        "history_build": _empty_embed_cache_bucket(),
        "query_eval": _empty_embed_cache_bucket(),
    }
    embed_cache_by_dataset: dict[str, dict[str, int]] = defaultdict(
        _empty_embed_cache_bucket
    )

    for ev in data.events:
        raw = ev.raw
        stage = ev.stage
        phase = (
            ev.phase
            if ev.phase in stage_totals
            else STAGE_TO_PHASE.get(stage, "history_build")
        )
        coarse_phase = "history_build" if phase == "history_build" else "query_eval"

        _accumulate_event_into_token_bucket(stage_totals[phase], raw)
        _accumulate_event_into_token_bucket(
            fine_totals.setdefault(stage, _empty_token_bucket()), raw
        )

        if phase == "history_build" and ev.history_id:
            _accumulate_event_into_token_bucket(
                history_tokens.setdefault(ev.history_id, _empty_token_bucket()), raw
            )
            _accum_latency_telemetry(history_latency_telemetry[ev.history_id], raw)
        elif phase == "retrieval" and ev.query_id:
            _accumulate_event_into_token_bucket(
                query_retrieval_tokens.setdefault(ev.query_id, _empty_token_bucket()),
                raw,
            )
            _accum_latency_telemetry(
                query_cutoff_stage_telemetry[(ev.query_id, None, "retrieval")], raw
            )
            if isinstance(raw.get("wall_ms"), (int, float)):
                query_cutoff_stage_wall_ms[(ev.query_id, None, "retrieval")] += float(
                    raw["wall_ms"]
                )
        elif phase in ("answer", "judge") and ev.query_id:
            _accumulate_event_into_token_bucket(
                query_cutoff_stage_tokens[(ev.query_id, ev.top_k, phase)], raw
            )
            _accum_latency_telemetry(
                query_cutoff_stage_telemetry[(ev.query_id, ev.top_k, phase)], raw
            )
            if isinstance(raw.get("wall_ms"), (int, float)):
                query_cutoff_stage_wall_ms[(ev.query_id, ev.top_k, phase)] += float(
                    raw["wall_ms"]
                )

        if stage == "embedding":
            _accumulate_embed_cache(embed_cache_total, raw)
            _accumulate_embed_cache(embed_cache_by_phase[coarse_phase], raw)
            _accumulate_embed_cache(embed_cache_by_dataset[ev.source_id], raw)
        else:
            _accumulate_llm_cache(llm_cache_total, raw)
            _accumulate_llm_cache(
                llm_cache_by_stage.setdefault(stage, _empty_llm_cache_bucket()), raw
            )
            _accumulate_llm_cache(llm_cache_by_phase[coarse_phase], raw)
            _accumulate_llm_cache(llm_cache_by_dataset[ev.source_id], raw)

    # Build per-question token rows and per-question duration rows.
    # For multi-cutoff runs, one row per (query_id, top_k). When a run has N cutoffs,
    # history_build and retrieval occur once per history / query; to keep sum(allocated) == run_total:
    #   history_build_allocated = history_raw / (queries_per_history[hid] * len(cutoffs))
    #   retrieval_allocated     = retrieval_raw / len(cutoffs)
    # For single-cutoff runs (len(cutoffs) == 1), retrieval_allocated == retrieval_raw
    # and history_build_allocated == history_raw / queries_per_history[hid].
    num_cutoffs = len(cutoffs)
    token_rows = []
    duration_rows = []

    stage_duration_samples: dict[str, list[float]] = {
        "history_build": [],
        "retrieval": [],
        "answer": [],
        "user_e2e": [],
        "judge": [],
        "query_total": [],
    }
    write_history_profiles: list[dict[str, Any]] = []
    write_ack_samples_ms: list[float] = []
    write_first_turn_ms: list[float] = []
    write_steady_turn_ms: list[float] = []
    write_ready_samples_ms: list[float] = []
    write_effective_turn_samples_ms: list[float] = []
    write_async_drain_samples_ms: list[float] = []
    write_tps_samples: list[float] = []
    write_by_length: dict[str, dict[str, Any]] = {
        key: {
            "bucket": key,
            "label": label,
            "histories": 0,
            "turns": 0,
            "ack_ms": [],
            "effective_turn_ms": [],
            "history_wall_s": [],
        }
        for key, label, _, _ in HISTORY_LENGTH_BUCKETS
    }
    write_total_wall_ms = 0.0
    write_total_turns = 0
    write_total_upstream_http_ms = 0.0
    write_total_admission_wait_ms = 0.0
    write_total_transport_wall_ms = 0.0
    write_has_admission_field = False
    write_modes_seen: set[str] = set()
    write_granularities_seen: set[str] = set()
    write_reused_histories = 0
    write_incomplete_histories = 0

    for h in sorted(data.histories, key=lambda item: (item.source_id, item.history_id)):
        if h.write_reused:
            write_reused_histories += 1
            continue
        if str(h.status or "").strip().lower() in {"failed", "blocked", "cancelled"}:
            write_incomplete_histories += 1
            continue
        if h.build_seconds is not None:
            stage_duration_samples["history_build"].append(float(h.build_seconds))
        h_wall_ms = float(h.build_seconds) * 1000.0 if h.build_seconds is not None else None
        h_prof = classify_write_history(
            history_wall_ms=h_wall_ms,
            turn_ack_ms=h.turn_ack_ms,
            turn_ready_ms=h.turn_ready_ms,
            deferred_build_wall_ms=h.deferred_build_wall_ms,
            has_queued_state=h.has_queued_state,
            event_count=h.event_count,
            write_granularity=h.write_granularity,
        )
        write_history_profiles.append(h_prof)
        if h_prof["history_wall_ms"] is not None:
            write_modes_seen.add(h_prof["write_mode"])
            write_granularities_seen.add(h_prof["write_granularity"])
            write_total_wall_ms += float(h_prof["history_wall_ms"])
            write_total_turns += int(h_prof["turns_count"])
        if h.turn_ack_ms:
            write_ack_samples_ms.extend(float(v) for v in h.turn_ack_ms if is_finite_number(v) and float(v) >= 0.0)
        if h_prof["first_turn_ack_ms"] is not None:
            write_first_turn_ms.append(float(h_prof["first_turn_ack_ms"]))
        write_steady_turn_ms.extend(h_prof["steady_turn_ack_ms"])
        if h_prof["turn_ready_ms"]:
            write_ready_samples_ms.extend(h_prof["turn_ready_ms"])
        elif h_prof["write_mode"] == "sync" and h.turn_ack_ms:
            write_ready_samples_ms.extend(float(v) for v in h.turn_ack_ms if is_finite_number(v) and float(v) >= 0.0)
        if h_prof["effective_turn_ms"] is not None:
            write_effective_turn_samples_ms.append(float(h_prof["effective_turn_ms"]))
        if h_prof["async_drain_ms"] is not None and float(h_prof["async_drain_ms"]) > 0.0:
            write_async_drain_samples_ms.append(float(h_prof["async_drain_ms"]))
        if h_prof["turns_per_second"] is not None:
            write_tps_samples.append(float(h_prof["turns_per_second"]))

        bkey, _ = history_length_bucket(h.event_count)
        wb = write_by_length[bkey]
        if h_prof["history_wall_ms"] is not None:
            wb["histories"] += 1
            wb["turns"] += int(h_prof["turns_count"])
            wb["history_wall_s"].append(float(h_prof["history_wall_ms"]) / 1000.0)
        if h.turn_ack_ms:
            wb["ack_ms"].extend(float(v) for v in h.turn_ack_ms if is_finite_number(v) and float(v) >= 0.0)
        if h_prof["effective_turn_ms"] is not None:
            wb["effective_turn_ms"].append(float(h_prof["effective_turn_ms"]))

        h_tel = history_latency_telemetry.get(h.history_id)
        if h_tel:
            write_total_upstream_http_ms += float(h_tel["upstream_http_ms"])
            write_total_admission_wait_ms += float(h_tel["admission_wait_ms"])
            write_total_transport_wall_ms += float(h_tel["transport_wall_ms"])
            if h_tel["has_admission_field"]:
                write_has_admission_field = True

    retrieval_all_ms: list[float] = []
    retrieval_net_ms: list[float] = []
    retrieval_local_ms: list[float] = []
    retrieval_cold_ms: list[float] = []
    retrieval_warm_ms: list[float] = []
    retrieval_local_only_ms: list[float] = []
    retrieval_by_ds: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: {"all_ms": [], "local_ms": [], "cold_ms": [], "warm_ms": []}
    )
    retrieval_by_len: dict[str, dict[str, Any]] = {
        key: {"bucket": key, "label": label, "all_ms": [], "local_ms": []}
        for key, label, _, _ in HISTORY_LENGTH_BUCKETS
    }
    retrieval_tot_wall_ms = 0.0
    retrieval_tot_local_ms = 0.0
    retrieval_tot_upstream_ms = 0.0
    retrieval_tot_admission_ms = 0.0
    retrieval_has_admission_field = False

    user_e2e_net_samples: list[float] = []
    user_e2e_cold_ans_samples: list[float] = []
    user_e2e_warm_ans_samples: list[float] = []
    answer_cold_count = 0
    answer_warm_count = 0
    judge_cold_count = 0
    judge_warm_count = 0
    upstream_stage_duration_samples: dict[str, list[float]] = {
        "answer": [],
        "judge": [],
        "query_total": [],
    }
    has_run_retrieval_telemetry = any(
        ev.phase == "retrieval" and is_finite_number(ev.raw.get("wall_ms"))
        for ev in data.events
    )

    for q in questions_ordered:
        hid = q.history_id
        shared_by = max(1, queries_per_history[hid])
        h_tok = history_tokens.get(hid, _empty_token_bucket())
        r_tok = query_retrieval_tokens.get(q.query_id, _empty_token_bucket())
        h_info = histories_by_id.get(hid)
        h_sec_raw = h_info.build_seconds if h_info is not None else None

        # Check whether answer/judge events were tagged with top_k or only untagged (legacy run)
        has_tagged_cutoffs = any(
            (q.query_id, k, st) in query_cutoff_stage_tokens
            for k in cutoffs
            for st in ("answer", "judge")
        )

        for k in cutoffs:
            o = outcomes_by_key.get((q.query_id, k))
            if has_tagged_cutoffs:
                a_tok = query_cutoff_stage_tokens.get(
                    (q.query_id, k, "answer"), _empty_token_bucket()
                )
                j_tok = query_cutoff_stage_tokens.get(
                    (q.query_id, k, "judge"), _empty_token_bucket()
                )
            else:
                # Legacy untagged query_eval logs: split evenly across cutoffs for allocation
                a_raw = query_cutoff_stage_tokens.get(
                    (q.query_id, None, "answer"), _empty_token_bucket()
                )
                j_raw = query_cutoff_stage_tokens.get(
                    (q.query_id, None, "judge"), _empty_token_bucket()
                )
                a_tok = {
                    field: round(val / num_cutoffs, 2) for field, val in a_raw.items()
                }
                j_tok = {
                    field: round(val / num_cutoffs, 2) for field, val in j_raw.items()
                }

            hist_div = shared_by * num_cutoffs
            h_alloc = {
                "prompt_tokens": round(h_tok["prompt_tokens"] / hist_div, 2),
                "completion_tokens": round(h_tok["completion_tokens"] / hist_div, 2),
                "total_tokens": round(h_tok["total_tokens"] / hist_div, 2),
                "logical_total_tokens": round(
                    h_tok["logical_total_tokens"] / hist_div, 2
                ),
                "embedding_tokens": round(h_tok["embedding_tokens"] / hist_div, 2),
            }
            r_alloc = {
                "prompt_tokens": round(r_tok["prompt_tokens"] / num_cutoffs, 2),
                "completion_tokens": round(r_tok["completion_tokens"] / num_cutoffs, 2),
                "total_tokens": round(r_tok["total_tokens"] / num_cutoffs, 2),
                "logical_total_tokens": round(
                    r_tok["logical_total_tokens"] / num_cutoffs, 2
                ),
                "embedding_tokens": round(r_tok["embedding_tokens"] / num_cutoffs, 2),
            }
            query_llm_total = round(
                r_alloc["total_tokens"] + a_tok["total_tokens"] + j_tok["total_tokens"],
                2,
            )
            query_llm_logical_total = round(
                r_alloc["logical_total_tokens"]
                + a_tok["logical_total_tokens"]
                + j_tok["logical_total_tokens"],
                2,
            )
            allocated_llm_total = round(h_alloc["total_tokens"] + query_llm_total, 2)
            allocated_llm_logical_total = round(
                h_alloc["logical_total_tokens"] + query_llm_logical_total, 2
            )
            allocated_embed_total = round(
                h_alloc["embedding_tokens"] + r_alloc["embedding_tokens"], 2
            )

            token_rows.append(
                {
                    "source_id": q.source_id,
                    "dataset_name": DATASET_LABELS.get(q.source_id, q.source_id),
                    "query_id": q.query_id,
                    "history_id": hid,
                    "history_shared_by": shared_by,
                    "top_k": k,
                    "stages": {
                        "history_build_raw": {
                            "prompt_tokens": h_tok["prompt_tokens"],
                            "completion_tokens": h_tok["completion_tokens"],
                            "total_tokens": h_tok["total_tokens"],
                            "logical_total_tokens": h_tok["logical_total_tokens"],
                            "embedding_tokens": h_tok["embedding_tokens"],
                        },
                        "history_build_allocated": h_alloc,
                        "retrieval": {
                            "prompt_tokens": r_alloc["prompt_tokens"],
                            "completion_tokens": r_alloc["completion_tokens"],
                            "total_tokens": r_alloc["total_tokens"],
                            "logical_total_tokens": r_alloc["logical_total_tokens"],
                            "embedding_tokens": r_alloc["embedding_tokens"],
                        },
                        "answer": {
                            "prompt_tokens": a_tok["prompt_tokens"],
                            "completion_tokens": a_tok["completion_tokens"],
                            "total_tokens": a_tok["total_tokens"],
                            "logical_total_tokens": a_tok["logical_total_tokens"],
                        },
                        "judge": {
                            "prompt_tokens": j_tok["prompt_tokens"],
                            "completion_tokens": j_tok["completion_tokens"],
                            "total_tokens": j_tok["total_tokens"],
                            "logical_total_tokens": j_tok["logical_total_tokens"],
                        },
                    },
                    "query_llm_total_tokens": query_llm_total,
                    "query_llm_logical_total_tokens": query_llm_logical_total,
                    "allocated_llm_total_tokens": allocated_llm_total,
                    "allocated_llm_logical_total_tokens": allocated_llm_logical_total,
                    "allocated_embedding_tokens": allocated_embed_total,
                }
            )

            # Per-question stage durations
            ret_sec_measured = o.retrieval_seconds if o is not None else None
            ret_sec = ret_sec_measured
            ans_sec = o.answer_seconds if o is not None else None
            jdg_sec = o.judge_seconds if o is not None else None
            if (
                ret_sec is None
                and (q.query_id, None, "retrieval") in query_cutoff_stage_wall_ms
            ):
                ret_sec = (
                    query_cutoff_stage_wall_ms[(q.query_id, None, "retrieval")] / 1000.0
                )
            if (
                ans_sec is None
                and (q.query_id, k, "answer") in query_cutoff_stage_wall_ms
            ):
                ans_sec = query_cutoff_stage_wall_ms[(q.query_id, k, "answer")] / 1000.0
            if (
                jdg_sec is None
                and (q.query_id, k, "judge") in query_cutoff_stage_wall_ms
            ):
                jdg_sec = query_cutoff_stage_wall_ms[(q.query_id, k, "judge")] / 1000.0

            ret_tel = query_cutoff_stage_telemetry.get((q.query_id, None, "retrieval"))
            ans_tel_key = (q.query_id, k if has_tagged_cutoffs else None, "answer")
            ans_tel = query_cutoff_stage_telemetry.get(ans_tel_key)
            jdg_tel_key = (q.query_id, k if has_tagged_cutoffs else None, "judge")
            jdg_tel = query_cutoff_stage_telemetry.get(jdg_tel_key)

            ret_transport_ms = float(ret_tel["transport_wall_ms"]) if ret_tel else 0.0
            ret_upstream_ms = float(ret_tel["upstream_http_ms"]) if ret_tel else 0.0
            ret_adm_ms = float(ret_tel["admission_wait_ms"]) if ret_tel else 0.0
            if ret_tel and ret_tel["upstream_calls"] > 0:
                ret_cache_state = "cold"
            elif ret_tel and ret_tel["lookups"] > 0:
                ret_cache_state = "warm"
            elif has_run_retrieval_telemetry:
                ret_cache_state = "local_only"
            else:
                ret_cache_state = "unknown"
            ret_ms = (float(ret_sec) * 1000.0) if ret_sec is not None else None
            ret_net_ms_val = (
                max(0.0, ret_ms - ret_adm_ms) if ret_ms is not None else None
            )
            has_query_ret_transport_timing = bool(ret_tel and ret_tel["has_wall_ms"])
            ret_local_ms_val = (
                max(0.0, float(ret_sec_measured) * 1000.0 - ret_transport_ms)
                if (
                    ret_sec_measured is not None
                    and (has_query_ret_transport_timing or ret_cache_state == "local_only")
                )
                else None
            )

            ans_adm_ms = float(ans_tel["admission_wait_ms"]) if ans_tel else 0.0
            ans_cache_state = (
                "cold"
                if (ans_tel and ans_tel["upstream_calls"] > 0)
                else (
                    "warm"
                    if (ans_tel and ans_tel["lookups"] > 0)
                    else "unknown"
                )
            )
            jdg_cache_state = (
                "cold"
                if (jdg_tel and jdg_tel["upstream_calls"] > 0)
                else (
                    "warm"
                    if (jdg_tel and jdg_tel["lookups"] > 0)
                    else "unknown"
                )
            )

            user_e2e_sec = (
                (float(ret_sec) + float(ans_sec))
                if (ret_sec is not None and ans_sec is not None)
                else None
            )
            user_e2e_net_sec = (
                max(0.0, user_e2e_sec - (ret_adm_ms + ans_adm_ms) / 1000.0)
                if user_e2e_sec is not None
                else None
            )

            h_sec_alloc = (h_sec_raw / hist_div) if h_sec_raw is not None else None
            known_query_parts = [
                v for v in (ret_sec, ans_sec, jdg_sec) if v is not None
            ]
            query_total_sec = sum(known_query_parts) if known_query_parts else None
            alloc_parts = [v for v in (h_sec_alloc, query_total_sec) if v is not None]
            alloc_total_sec = sum(alloc_parts) if alloc_parts else None

            if k == primary_cutoff:
                if ret_sec is not None and ret_ms is not None:
                    stage_duration_samples["retrieval"].append(float(ret_sec))
                    retrieval_all_ms.append(ret_ms)
                    if ret_net_ms_val is not None:
                        retrieval_net_ms.append(ret_net_ms_val)
                    if ret_local_ms_val is not None:
                        retrieval_local_ms.append(ret_local_ms_val)
                        retrieval_tot_local_ms += ret_local_ms_val
                    retrieval_tot_wall_ms += ret_ms
                    retrieval_tot_upstream_ms += ret_upstream_ms
                    retrieval_tot_admission_ms += ret_adm_ms
                    if ret_tel and ret_tel["has_admission_field"]:
                        retrieval_has_admission_field = True
                    if ret_cache_state == "cold":
                        retrieval_cold_ms.append(
                            ret_net_ms_val if ret_net_ms_val is not None else ret_ms
                        )
                        retrieval_by_ds[q.source_id]["cold_ms"].append(
                            ret_net_ms_val if ret_net_ms_val is not None else ret_ms
                        )
                    elif ret_cache_state == "warm":
                        retrieval_warm_ms.append(ret_ms)
                        retrieval_by_ds[q.source_id]["warm_ms"].append(ret_ms)
                    elif ret_cache_state == "local_only":
                        retrieval_local_only_ms.append(ret_ms)
                    retrieval_by_ds[q.source_id]["all_ms"].append(ret_ms)
                    if ret_local_ms_val is not None:
                        retrieval_by_ds[q.source_id]["local_ms"].append(ret_local_ms_val)
                    bkey, _ = history_length_bucket(
                        h_info.event_count if h_info is not None else 0
                    )
                    retrieval_by_len[bkey]["all_ms"].append(ret_ms)
                    if ret_local_ms_val is not None:
                        retrieval_by_len[bkey]["local_ms"].append(ret_local_ms_val)
                if ans_sec is not None:
                    stage_duration_samples["answer"].append(float(ans_sec))
                    if ans_cache_state == "cold":
                        answer_cold_count += 1
                        upstream_stage_duration_samples["answer"].append(
                            float(ans_sec)
                        )
                    elif ans_cache_state == "warm":
                        answer_warm_count += 1
                if user_e2e_sec is not None:
                    stage_duration_samples["user_e2e"].append(float(user_e2e_sec))
                    if user_e2e_net_sec is not None:
                        user_e2e_net_samples.append(user_e2e_net_sec)
                    if ans_cache_state == "cold" and user_e2e_net_sec is not None:
                        user_e2e_cold_ans_samples.append(user_e2e_net_sec)
                    elif ans_cache_state == "warm" and user_e2e_net_sec is not None:
                        user_e2e_warm_ans_samples.append(user_e2e_net_sec)
                if jdg_sec is not None:
                    stage_duration_samples["judge"].append(float(jdg_sec))
                    if jdg_cache_state == "cold":
                        judge_cold_count += 1
                        upstream_stage_duration_samples["judge"].append(
                            float(jdg_sec)
                        )
                    elif jdg_cache_state == "warm":
                        judge_warm_count += 1
                if query_total_sec is not None:
                    stage_duration_samples["query_total"].append(float(query_total_sec))
                    if (
                        ans_cache_state != "warm"
                        and jdg_cache_state != "warm"
                        and ret_cache_state != "warm"
                        and (
                            ans_cache_state == "cold"
                            or jdg_cache_state == "cold"
                            or ret_cache_state == "cold"
                        )
                    ):
                        upstream_stage_duration_samples["query_total"].append(
                            float(query_total_sec)
                        )

            duration_rows.append(
                {
                    "source_id": q.source_id,
                    "dataset_name": DATASET_LABELS.get(q.source_id, q.source_id),
                    "query_id": q.query_id,
                    "history_id": hid,
                    "history_shared_by": shared_by,
                    "top_k": k,
                    "stages_seconds": {
                        "history_build_raw": _round_opt(h_sec_raw, 3),
                        "history_build_allocated": _round_opt(h_sec_alloc, 3),
                        "retrieval": _round_opt(ret_sec, 3),
                        "answer": _round_opt(ans_sec, 3),
                        "judge": _round_opt(jdg_sec, 3),
                    },
                    "retrieval_ms": _round_opt(ret_ms, 2),
                    "retrieval_net_ms": _round_opt(ret_net_ms_val, 2),
                    "retrieval_local_ms": _round_opt(ret_local_ms_val, 2),
                    "retrieval_cache_state": ret_cache_state,
                    "answer_cache_state": ans_cache_state,
                    "judge_cache_state": jdg_cache_state,
                    "user_e2e_seconds": _round_opt(user_e2e_sec, 3),
                    "user_e2e_net_seconds": _round_opt(user_e2e_net_sec, 3),
                    "query_total_seconds": _round_opt(query_total_sec, 3),
                    "allocated_total_seconds": _round_opt(alloc_total_sec, 3),
                }
            )

    all_llm = _empty_token_bucket()
    for bucket in stage_totals.values():
        for field_name in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "logical_prompt_tokens",
            "logical_completion_tokens",
            "logical_total_tokens",
            "upstream_requests",
            "requests",
        ):
            all_llm[field_name] += bucket[field_name]
    # Subtract embedding requests from all_llm request counters
    embed_fine = fine_totals["embedding"]
    all_llm["requests"] -= embed_fine["requests"]
    all_llm["upstream_requests"] -= embed_fine["upstream_requests"]

    all_embedding = {
        "total_tokens": embed_cache_total["embedding_tokens"],
        "upstream_requests": embed_cache_total["upstream_requests"],
        "upstream_items": embed_cache_total["upstream_items"],
    }

    # Assemble Phase 49 structured latency_profile (write / retrieval / user_e2e / benchmark_wall).
    write_mode_overall = (
        "async"
        if "async" in write_modes_seen
        else ("sync" if "sync" in write_modes_seen else "unknown")
    )
    write_granularity_overall = (
        "batch"
        if "batch" in write_granularities_seen and "turn" not in write_granularities_seen
        else ("mixed" if len(write_granularities_seen) > 1 else (next(iter(write_granularities_seen), "turn")))
    )
    weighted_effective_turn_ms = (
        round(write_total_wall_ms / write_total_turns, 3)
        if write_total_turns > 0 and write_total_wall_ms > 0.0
        else None
    )
    overall_tps = (
        round(write_total_turns / (write_total_wall_ms / 1000.0), 3)
        if write_total_turns > 0 and write_total_wall_ms > 0.0
        else None
    )
    ret_cold_n = len(retrieval_cold_ms)
    ret_warm_n = len(retrieval_warm_ms)
    ret_total_n = len(retrieval_all_ms)
    ret_cold_ratio_pct = (
        round(ret_cold_n * 100.0 / ret_total_n, 2) if ret_total_n > 0 else None
    )
    ans_classified = answer_cold_count + answer_warm_count
    ans_cache_hit_pct = (
        round(answer_warm_count * 100.0 / ans_classified, 2)
        if ans_classified > 0
        else None
    )
    jdg_classified = judge_cold_count + judge_warm_count
    jdg_cache_hit_pct = (
        round(judge_warm_count * 100.0 / jdg_classified, 2)
        if jdg_classified > 0
        else None
    )
    llm_cache_summary_total = _finalize_llm_cache(llm_cache_total)
    stage_sum_s = {
        "history_build": sum(stage_duration_samples["history_build"]),
        "retrieval": sum(stage_duration_samples["retrieval"]),
        "answer": sum(stage_duration_samples["answer"]),
        "judge": sum(stage_duration_samples["judge"]),
    }
    stage_total_sum_s = sum(stage_sum_s.values())
    stage_share_pct = {
        k: (round(v * 100.0 / stage_total_sum_s, 2) if stage_total_sum_s > 0 else None)
        for k, v in stage_sum_s.items()
    }
    succeeded_primary = int(overall_accuracy["succeeded_questions"])
    effective_qpm = (
        round(succeeded_primary / (float(data.total_wall_seconds) / 60.0), 2)
        if data.total_wall_seconds is not None and float(data.total_wall_seconds) > 0
        else None
    )
    latency_profile: dict[str, Any] = {
        "write": {
            "write_mode": write_mode_overall,
            "write_granularity": write_granularity_overall,
            "histories_count": len(stage_duration_samples["history_build"]),
            "reused_histories_count": write_reused_histories,
            "incomplete_histories_count": write_incomplete_histories,
            "turns_count": write_total_turns,
            "add_ack_ms": compute_distribution(write_ack_samples_ms, digits=2),
            "first_turn_ack_ms": compute_distribution(write_first_turn_ms, digits=2),
            "steady_turn_ack_ms": compute_distribution(write_steady_turn_ms, digits=2),
            "add_ready_ms": compute_distribution(write_ready_samples_ms, digits=2),
            "effective_turn_ms": compute_distribution(
                write_effective_turn_samples_ms, digits=2
            ),
            "weighted_effective_turn_ms": weighted_effective_turn_ms,
            "async_drain_ms": compute_distribution(write_async_drain_samples_ms, digits=2),
            "turns_per_second": compute_distribution(write_tps_samples, digits=3),
            "overall_turns_per_second": overall_tps,
            "transport_totals_ms": {
                "history_wall_ms": round(write_total_wall_ms, 2),
                "sum_upstream_http_ms": round(write_total_upstream_http_ms, 2),
                "sum_admission_wait_ms": (
                    round(write_total_admission_wait_ms, 2)
                    if write_has_admission_field
                    else None
                ),
                "sum_transport_wall_ms": round(write_total_transport_wall_ms, 2),
            },
            "by_history_length": [
                {
                    "bucket": wb["bucket"],
                    "label": wb["label"],
                    "histories": wb["histories"],
                    "turns": wb["turns"],
                    "add_ack_ms": compute_distribution(wb["ack_ms"], digits=2),
                    "effective_turn_ms": compute_distribution(
                        wb["effective_turn_ms"], digits=2
                    ),
                    "history_build_seconds": compute_distribution(
                        wb["history_wall_s"], digits=2
                    ),
                }
                for wb in write_by_length.values()
                if wb["histories"] > 0
            ],
        },
        "retrieval": {
            "all_ms": compute_distribution(retrieval_all_ms, digits=2),
            "net_ms": compute_distribution(retrieval_net_ms, digits=2),
            "local_engine_ms": compute_distribution(retrieval_local_ms, digits=2),
            "cold_ms": compute_distribution(retrieval_cold_ms, digits=2),
            "warm_ms": compute_distribution(retrieval_warm_ms, digits=2),
            "local_only_ms": compute_distribution(retrieval_local_only_ms, digits=2),
            "cold_count": ret_cold_n,
            "warm_count": ret_warm_n,
            "cold_ratio_percent": ret_cold_ratio_pct,
            "transport_totals_ms": {
                "retrieval_wall_ms": round(retrieval_tot_wall_ms, 2),
                "local_engine_ms": round(retrieval_tot_local_ms, 2),
                "upstream_http_ms": round(retrieval_tot_upstream_ms, 2),
                "admission_wait_ms": (
                    round(retrieval_tot_admission_ms, 2)
                    if retrieval_has_admission_field
                    else None
                ),
            },
            "by_dataset": [
                {
                    "source_id": src,
                    "dataset_name": DATASET_LABELS.get(src, src),
                    "all_ms": compute_distribution(vals["all_ms"], digits=2),
                    "local_engine_ms": compute_distribution(vals["local_ms"], digits=2),
                    "cold_ms": compute_distribution(vals["cold_ms"], digits=2),
                    "warm_ms": compute_distribution(vals["warm_ms"], digits=2),
                }
                for src, vals in sorted(retrieval_by_ds.items())
            ],
            "by_history_length": [
                {
                    "bucket": rb["bucket"],
                    "label": rb["label"],
                    "all_ms": compute_distribution(rb["all_ms"], digits=2),
                    "local_engine_ms": compute_distribution(rb["local_ms"], digits=2),
                }
                for rb in retrieval_by_len.values()
                if rb["all_ms"]
            ],
        },
        "user_e2e": {
            "all_seconds": compute_distribution(
                stage_duration_samples["user_e2e"], digits=4
            ),
            "net_seconds": compute_distribution(user_e2e_net_samples, digits=4),
            "cold_answer_seconds": compute_distribution(
                user_e2e_cold_ans_samples, digits=4
            ),
            "warm_answer_seconds": compute_distribution(
                user_e2e_warm_ans_samples, digits=4
            ),
            "answer_cold_count": answer_cold_count,
            "answer_warm_count": answer_warm_count,
            "answer_cache_hit_rate_percent": ans_cache_hit_pct,
        },
        "llm_upstream": {
            "answer_seconds": compute_distribution(
                upstream_stage_duration_samples["answer"], digits=4
            ),
            "judge_seconds": compute_distribution(
                upstream_stage_duration_samples["judge"], digits=4
            ),
            "query_total_seconds": compute_distribution(
                upstream_stage_duration_samples["query_total"], digits=4
            ),
            "answer_cold_count": answer_cold_count,
            "answer_warm_count": answer_warm_count,
            "answer_cache_hit_rate_percent": ans_cache_hit_pct,
            "judge_cold_count": judge_cold_count,
            "judge_warm_count": judge_warm_count,
            "judge_cache_hit_rate_percent": jdg_cache_hit_pct,
        },
        "benchmark_wall": {
            "run_wall_seconds": _round_opt(data.total_wall_seconds, 3),
            "effective_qpm": effective_qpm,
            "stage_time_share_percent": stage_share_pct,
        },
    }

    report: dict[str, Any] = {
        "schema_version": DAILY_REPORT_SCHEMA_VERSION,
        "report_kind": DAILY_REPORT_KIND,
        "generated_at": now_iso,
        "1_test_subject": {
            "subject_id": str(data.subject.get("subject_id", "unknown")),
            "subject_name": str(data.subject.get("subject_name", "Unknown")),
            "subject_type": str(data.subject.get("subject_type", "agent_memory")),
            **({"access_mode": data.subject["access_mode"]} if data.subject.get("access_mode") else {}),
            **({"mcp_calls": data.subject["mcp_calls"]} if "mcp_calls" in data.subject else {}),
            "repository": str(data.subject.get("repository", "")),
            **(
                {"sut_repo": str(data.subject["sut_repo"])}
                if data.subject.get("sut_repo")
                else {}
            ),
            **(
                {"ref": str(data.subject["ref"])}
                if data.subject.get("ref")
                else {}
            ),
            **(
                {"sut_branch": str(data.subject["sut_branch"])}
                if data.subject.get("sut_branch")
                else {}
            ),
            **(
                {"sut_mr": str(data.subject["sut_mr"])}
                if data.subject.get("sut_mr")
                else {}
            ),
            **(
                {"is_custom_branch": True}
                if data.subject.get("is_custom_branch")
                else {}
            ),
            **(
                {"is_official_main": bool(data.subject["is_official_main"])}
                if "is_official_main" in data.subject
                else {}
            ),
            "commit": str(data.subject.get("commit", "")),
            "kit_commit": str(data.subject.get("kit_commit", "")),
            "run_id": data.run_id,
            "run_date": data.run_date,
            "started_at": data.started_at,
            "finished_at": data.finished_at,
            "total_wall_seconds": _round_opt(data.total_wall_seconds, 3),
            **(
                {"completion_reason": str(data.subject["completion_reason"])}
                if data.subject.get("completion_reason")
                else {}
            ),
            **(
                {"time_limit_seconds": _round_opt(data.subject["time_limit_seconds"], 1)}
                if data.subject.get("time_limit_seconds") is not None
                else {}
            ),
            "selection": {
                "selection_key": str(data.selection.get("selection_key", "")),
                "selection_digest": str(data.selection.get("selection_digest", "")),
                "dataset_count": len({q.source_id for q in questions_ordered}),
                "history_count": len(histories_by_id),
                "question_count": len(questions_ordered),
                "event_count": sum(h.event_count for h in data.histories),
                "datasets": sorted({q.source_id for q in questions_ordered}),
            },
        },
        "2_config_group": {
            "config_group": str(
                data.config_group.get("name")
                or data.config_group.get("config_group")
                or "default"
            ),
            "description": str(data.config_group.get("description", "")),
            "method_fingerprint": str(data.config_group.get("method_fingerprint", "")),
            "deployment_id": str(data.config_group.get("deployment_id", "")),
            "cutoffs": list(cutoffs),
            "primary_cutoff": primary_cutoff,
            "workers": data.config_group.get("workers"),
            "llm": dict(data.config_group.get("llm") or {}),
            **(
                {"qa_llm": dict(data.config_group["qa_llm"])}
                if isinstance(data.config_group.get("qa_llm"), Mapping)
                else {}
            ),
            **(
                {"judge_llm": dict(data.config_group["judge_llm"])}
                if isinstance(data.config_group.get("judge_llm"), Mapping)
                else {}
            ),
            "embedding": dict(data.config_group.get("embedding") or {}),
            "system_params": dict(data.config_group.get("system_params") or {}),
            "cache_policy": dict(data.config_group.get("cache_policy") or {}),
            **(
                {"profile_metadata": dict(data.config_group["profile_metadata"])}
                if isinstance(data.config_group.get("profile_metadata"), Mapping)
                else {}
            ),
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": primary_cutoff,
            "overall_accuracy": overall_accuracy,
            "failure_diagnosis_summary": failure_diagnosis_summary,
            "questions": question_result_rows,
        },
        "4_question_token_usage_by_stage": {
            "accounting_note": (
                "记忆构建阶段统计所属对话历史的建库实际消耗；同一历史被多道题目共享时，同时列出原始值与按题均摊值，"
                "所有题目均摊值之和与本次运行真实总消耗严格一致。缓存命中的请求实际消耗记为 0，含缓存命中的等效消耗另行统计。"
            ),
            "totals_by_stage": {
                **stage_totals,
                "all_llm": all_llm,
                "all_embedding": all_embedding,
                "fine_grained": fine_totals,
            },
            "questions": token_rows,
        },
        "5_question_duration_by_stage": {
            "accounting_note": (
                "记忆构建阶段统计所属对话历史的建库耗时与单轮写入时延（支持同步/异步双口径）；多题共享历史时同时列出原始耗时与按题均摊耗时。"
                "用户侧端到端（User E2E）= 记忆检索 + 答案生成（不含判分）；单题评测总耗时 = 记忆检索 + 答案生成 + 自动判分。"
            ),
            "summary": {
                "run_wall_seconds": _round_opt(data.total_wall_seconds, 3),
                "by_stage_seconds": {
                    name: _percentile_summary(values)
                    for name, values in stage_duration_samples.items()
                },
                "upstream_only_by_stage_seconds": {
                    "answer": {
                        **_percentile_summary(
                            upstream_stage_duration_samples["answer"]
                        ),
                        "upstream_sample_count": len(
                            upstream_stage_duration_samples["answer"]
                        ),
                        "wall_sample_count": len(
                            stage_duration_samples["answer"]
                        ),
                        "cache_hit_rate_percent": ans_cache_hit_pct,
                    },
                    "judge": {
                        **_percentile_summary(
                            upstream_stage_duration_samples["judge"]
                        ),
                        "upstream_sample_count": len(
                            upstream_stage_duration_samples["judge"]
                        ),
                        "wall_sample_count": len(
                            stage_duration_samples["judge"]
                        ),
                        "cache_hit_rate_percent": jdg_cache_hit_pct,
                    },
                    "query_total": {
                        **_percentile_summary(
                            upstream_stage_duration_samples["query_total"]
                        ),
                        "upstream_sample_count": len(
                            upstream_stage_duration_samples["query_total"]
                        ),
                        "wall_sample_count": len(
                            stage_duration_samples["query_total"]
                        ),
                        "cache_hit_rate_percent": llm_cache_summary_total.get(
                            "hit_rate_percent"
                        ),
                    },
                },
            },
            "latency_profile": latency_profile,
            "questions": duration_rows,
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {
                **_finalize_llm_cache(llm_cache_total),
                "by_stage": {
                    stage: _finalize_llm_cache(bucket)
                    for stage, bucket in sorted(llm_cache_by_stage.items())
                },
                "by_phase": {
                    phase: _finalize_llm_cache(bucket)
                    for phase, bucket in sorted(llm_cache_by_phase.items())
                },
                "by_dataset": {
                    src: _finalize_llm_cache(bucket)
                    for src, bucket in sorted(llm_cache_by_dataset.items())
                },
            },
            "embedding_cache": {
                **_finalize_embed_cache(embed_cache_total),
                "by_phase": {
                    phase: _finalize_embed_cache(bucket)
                    for phase, bucket in sorted(embed_cache_by_phase.items())
                },
                "by_dataset": {
                    src: _finalize_embed_cache(bucket)
                    for src, bucket in sorted(embed_cache_by_dataset.items())
                },
            },
        },
    }
    report["report_content_sha256"] = _canonical_sha256(report)
    return report


def _fmt_num(value: Any, *, digits: int = 2) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "—"
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.{digits}f}"
    return str(value)


def _fmt_pct(value: float | None) -> str:
    if value is None or isinstance(value, bool) or not math.isfinite(float(value)):
        return "—"
    return f"{float(value):.2f}%"


def _fmt_toggle(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return "开启"
    if text in {"0", "false", "no", "off"}:
        return "关闭"
    return "开启" if bool(value) else "关闭"


def _fmt_cache_mode(mode: Any) -> str:
    text = str(mode or "").strip()
    if not text:
        return "—"
    return {
        "read_write": "读写缓存",
        "read-write": "读写缓存",
        "read_only": "只读缓存",
        "read-only": "只读缓存",
        "bypass": "关闭（直连）",
        "off": "关闭",
        "disabled": "关闭",
    }.get(text, text)


_SYSTEM_PARAM_KEY_LABELS = {
    "infer": "记忆推理",
    "classifier": "分类器",
    "engine": "记忆引擎",
    "query_rewrite_enabled": "查询改写",
    "schema_temporal_enabled": "时序结构化",
    "feature_arm": "实验分组",
    "adapter": "适配器",
    "recall_paths": "召回路径",
    "rerank_enabled": "重排",
    "stem_english": "英文词干化",
    "neighbour_candidates": "邻居扩展",
    "chunk_size": "分块大小",
    "chunk_overlap": "分块重叠",
    "batch_size": "批大小",
    "embed_max_concurrency": "向量并发数",
    "tokenizer": "分词器",
}

_SYSTEM_PARAM_VAL_LABELS = {
    "keyword": "关键词",
    "llm": "大模型",
    "dense": "向量",
}

_METRIC_NAME_LABELS = {
    "longmemeval_accuracy": "LongMemEval 准确率",
    "locomo_accuracy": "LoCoMo 准确率",
    "locomo_f1": "LoCoMo F1",
    "beam_rubric_mean": "BEAM 要点均分",
    "beam_rubric_score": "BEAM 要点得分",
    "personamem_mcq_accuracy": "PersonaMem 选择题准确率",
    "personamem_open_ended_narrow_score": "PersonaMem 开放题得分",
    "groupmembench_accuracy": "GroupMemBench 准确率",
    "halumem_accuracy": "HaluMem 准确率",
    "lifebench_zh_score_points_ratio": "LifeBench 中文要点得分",
    "perltqa_zh_accuracy": "PerLTQA 中文准确率",
    "timlmembench_zh_accuracy": "TimlMemBench 中文准确率",
    "accuracy": "准确率",
    "llm_judge_accuracy": "大模型判分准确率",
}


def _fmt_task_family(family: Any) -> str:
    text = str(family or "").strip()
    if not text:
        return "—"
    return TASK_FAMILY_LABELS.get(text, text)


def _fmt_metric_name(metric: Any) -> str:
    text = str(metric or "").strip()
    if not text:
        return "—"
    return _METRIC_NAME_LABELS.get(text, text)


def _fmt_system_params(params: Mapping[str, Any] | None) -> str:
    if not params:
        return "默认配置"
    parts: list[str] = []
    for key in sorted(params):
        label = _SYSTEM_PARAM_KEY_LABELS.get(key, key)
        val = params[key]
        if isinstance(val, bool):
            val_text = "开启" if val else "关闭"
        elif isinstance(val, (list, tuple)):
            val_text = (
                " / ".join(_SYSTEM_PARAM_VAL_LABELS.get(str(x), str(x)) for x in val)
                if val
                else "无"
            )
        elif val is None or val == "":
            val_text = "—"
        else:
            val_text = _SYSTEM_PARAM_VAL_LABELS.get(str(val), str(val))
        parts.append(f"{label}：{val_text}")
    return "；".join(parts)


def _fmt_question_status(status: Any) -> str:
    text = str(status or "").strip()
    if not text:
        return "—"
    return {
        "succeeded": "完成",
        "failed": "失败",
        "blocked": "阻塞",
        "missing": "缺失",
    }.get(text, text)


def _fmt_llm_stage(stage: str) -> str:
    return {
        "extract": "记忆抽取",
        "dedup.single": "单条去重",
        "dedup.batch": "批量去重",
        "merge": "记忆合并",
        "query_rewrite": "查询改写",
        "retrieval": "记忆检索",
        "answer": "答案生成",
        "judge": "自动判分",
        "classify": "意图分类",
        "classifier": "意图分类",
    }.get(stage, stage)


def _fmt_evidence_hit(ev: Mapping[str, Any] | None) -> str:
    if not isinstance(ev, Mapping) or not ev.get("gold_total"):
        return "—"
    hits = ev.get("retrieved_hits")
    total = ev.get("gold_total")
    rank = ev.get("first_gold_rank")
    if hits is None:
        return "—"
    if rank is not None:
        return f"{hits}/{total} (#{rank})"
    return f"{hits}/{total}"


_FINAL_ANSWER_LABEL_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s*)?(?:\*\*)?(?:final\s+answer|answer|最终答案|答案)(?:\*\*)?\s*[:：][ \t]*",
    re.IGNORECASE,
)


def _extract_final_answer(model_answer: str) -> tuple[str, bool]:
    """Return (final_answer_text, has_cot_process) from a raw model answer."""
    text = (model_answer or "").strip()
    if not text:
        return "", False
    matches = list(_FINAL_ANSWER_LABEL_RE.finditer(text))
    for match in reversed(matches):
        tail = text[match.end() :].strip()
        if tail:
            has_cot = match.start() > 20 or len(text) > len(tail) + 40
            return tail, has_cot
    return text, False


_HEX_HASH_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{24,}$")
_INLINE_BOLD_RE = re.compile(r"\*\*([^\n*][^\n]*?)\*\*")


def _fmt_embed_digest(digest: Any) -> str:
    text = str(digest or "").strip()
    if not text:
        return "—"
    if _HEX_HASH_RE.match(text):
        return text[:16]
    if len(text) > 48:
        return text[:48] + "…"
    return text


def _render_inline_bold_html(text: str) -> str:
    """Escape untrusted text first, then safely render **bold** spans."""
    escaped = escape(str(text or ""))
    return _INLINE_BOLD_RE.sub(r"<strong>\1</strong>", escaped)


def _texts_identical_ignoring_ws(a: str, b: str) -> bool:
    na = re.sub(r"\s+", "", str(a or ""))
    nb = re.sub(r"\s+", "", str(b or ""))
    return bool(na) and na == nb


def _question_time_label(source_id: str) -> str:
    return "会话起始时间" if source_id == "locomo_refined" else "提问时间"


def _md_code_fence(text: str, lang: str = "text") -> list[str]:
    runs = re.findall(r"`+", text or "")
    fence = "`" * max(3, max((len(r) for r in runs), default=0) + 1)
    return [f"{fence}{lang}", text, fence]


def _md_inline(value: Any) -> str:
    return escape(re.sub(r"[\r\n]+", " ", str(value or "")).strip(), quote=False)


def _select_md_contexts(
    ctxs: Sequence[Mapping[str, Any]], *, top_limit: int = 12
) -> list[Mapping[str, Any]]:
    selected: list[Mapping[str, Any]] = []
    for idx, ctx in enumerate(ctxs):
        if idx < top_limit or ctx.get("is_gold"):
            selected.append(ctx)
    return selected


def _failed_questions_ordered(
    questions: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    failed = [
        q
        for q in questions
        if isinstance(q.get("diagnosis"), Mapping)
        and q["diagnosis"].get("code") not in {"", "passed"}
    ]
    failed.sort(
        key=lambda q: (
            0 if q.get("is_primary_cutoff", True) else 1,
            int(q.get("index") or 0),
        )
    )
    return failed


def _render_failed_question_details_md(
    questions: Sequence[Mapping[str, Any]],
    *,
    max_items: int = 80,
) -> tuple[list[str], set[int]]:
    failed = _failed_questions_ordered(questions)
    if not failed:
        return [], set()
    cutoffs_present = sorted(
        {int(q["top_k"]) for q in failed if q.get("top_k") is not None}
    )
    cutoff_note = (
        f"，含多档位 Top {'/'.join(str(k) for k in cutoffs_present)}，主评档位优先"
        if len(cutoffs_present) > 1
        else ""
    )
    out: list[str] = [
        "",
        f"### 错题根因详情（共 {len(failed)} 题{cutoff_note}）",
        "",
    ]
    anchored_indices: set[int] = set()
    for q in failed[:max_items]:
        q_idx = int(q["index"])
        anchored_indices.add(q_idx)
        diag = q.get("diagnosis") or {}
        ev = q.get("evidence_check") or {}
        q_preview = re.sub(r"[\r\n]+", " ", str(q.get("question") or "")).strip()
        if len(q_preview) > 72:
            q_preview = q_preview[:71] + "…"
        out.append(f'<a id="q-{q_idx}"></a>')
        out.append("<details>")
        out.append(
            f"<summary><strong>#{q_idx} · {escape(str(q['dataset_name']))}"
            f" · <code>{escape(str(q['query_id']))}</code></strong>"
            f" · {escape(_fmt_task_family(q.get('canonical_family') or q.get('raw_family')))}"
            f" · Top {escape(str(q['top_k']))}"
            f" · 得分 {escape(_fmt_num(q.get('score'), digits=4))}"
            f" · <strong>{escape(str(diag.get('label', '—')))}</strong>"
            f" — {escape(q_preview or '—')}</summary>"
        )
        out.append("")
        out.append(
            f"- **诊断结论**：**{_md_inline(diag.get('label', '—'))}** — {_md_inline(diag.get('reason', '—'))}"
        )
        q_time = (
            f"（{_question_time_label(str(q.get('source_id') or ''))}：`{_md_inline(q['question_time'])}`）"
            if q.get("question_time")
            else ""
        )
        out.append(f"- **题干**{q_time}：{_md_inline(q.get('question')) or '—'}")
        refs = q.get("reference_answers") or []
        if refs:
            out.append(f"- **标准答案**：{' / '.join(_md_inline(r) for r in refs)}")
        rubrics = q.get("rubric_items") or []
        if rubrics:
            out.append("- **评分要点**：" + "；".join(_md_inline(r) for r in rubrics))
        final_ans, has_cot = _extract_final_answer(str(q.get("model_answer") or ""))
        if final_ans:
            out.append(f"- **模型最终答案**：{_md_inline(final_ans)}")
        if q.get("error"):
            out.append(f"- **运行报错**：`{_md_inline(q['error'])}`")
        if q.get("judge_rationale"):
            out.append(f"- **判分理由**：{_md_inline(q['judge_rationale'])}")
        if q.get("model_answer") and has_cot:
            out.extend(["", "**完整作答过程**：", ""])
            out.extend(_md_code_fence(str(q["model_answer"]), "text"))

        gold_items = ev.get("gold_items") or []
        if gold_items:
            out.extend(["", "**标准证据核查**：", ""])
            out.extend(
                _md_table(
                    [
                        "证据标识",
                        "原始时间",
                        "入库状态",
                        "Top K 命中",
                        "原文 / 抽取片段",
                    ],
                    [
                        [
                            g.get("event_id") or g.get("session_id") or "—",
                            g.get("timestamp") or "—",
                            "已入库"
                            if g.get("persisted_in_store") is True
                            else (
                                "未落库"
                                if g.get("persisted_in_store") is False
                                else "—"
                            ),
                            f"第 {g['retrieved_rank']} 位"
                            + (
                                "（文本缺日期）"
                                if g.get("timestamp")
                                and g.get("retrieved_content_has_date") is False
                                else ""
                            )
                            if g.get("retrieved_in_top_k")
                            else "未命中",
                            (g.get("text") or "—")
                            + (
                                " ｜ 落库记忆："
                                + "；".join(
                                    "与原始对话一致"
                                    if _texts_identical_ignoring_ws(
                                        str(g.get("text") or ""),
                                        str(s.get("content") or ""),
                                    )
                                    else str(s.get("content") or "")
                                    for s in g.get("persisted_snippets") or []
                                    if s.get("content")
                                )
                                if any(
                                    s.get("content")
                                    for s in g.get("persisted_snippets") or []
                                )
                                else ""
                            ),
                        ]
                        for g in gold_items
                    ],
                )
            )
        ctxs = q.get("retrieved_contexts") or []
        if ctxs:
            shown_ctxs = _select_md_contexts(ctxs, top_limit=12)
            out.extend(
                [
                    "",
                    f"**实际召回片段（展示 {len(shown_ctxs)} 条 / 共保留 {len(ctxs)} 条，含全部金标命中）**：",
                    "",
                ]
            )
            out.extend(
                _md_table(
                    ["排名", "金标", "分数", "元数据时间", "送入作答模型的文本"],
                    [
                        [
                            c.get("rank", "—"),
                            "★ 命中" if c.get("is_gold") else "—",
                            _fmt_num(c.get("score"), digits=4),
                            c.get("timestamp") or "—",
                            c.get("content") or "—",
                        ]
                        for c in shown_ctxs
                    ],
                )
            )
        out.extend(["", "[↑ 返回明细表](#每道题结果明细)", "", "</details>", ""])
    if len(failed) > max_items:
        out.append(
            f"> 其余 {len(failed) - max_items} 道错题详见 `daily_eval_report.json`。"
        )
    return out, anchored_indices


def _md_escape(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    lines = [
        "| " + " | ".join(_md_escape(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_escape(cell) for cell in row) + " |")
    return lines


def render_daily_report_markdown(report: Mapping[str, Any]) -> str:
    """Render the fixed 6-section Markdown daily report."""
    s1 = report["1_test_subject"]
    s2 = report["2_config_group"]
    s3 = report["3_question_results_and_accuracy"]
    s4 = report["4_question_token_usage_by_stage"]
    s5 = report["5_question_duration_by_stage"]
    s6 = report["6_cache_hit_rate_stats"]
    acc = s3["overall_accuracy"]
    sel = s1["selection"]
    llm_cfg = s2.get("llm") or {}
    emb_cfg = s2.get("embedding") or {}
    cache_cfg = s2.get("cache_policy") or {}

    lines: list[str] = [
        f"# 每日评测报告 — {s1['subject_name']}（{s2['config_group']}）",
        "",
        f"> 评测日期：{s1['run_date']} | 生成时间：{report['generated_at']} | 任务编号：`{s1['run_id']}` | 校验摘要：`{report['report_content_sha256'][:12]}`",
        "",
        "## 1. 测试对象",
        "",
    ]
    lines.extend(
        _md_table(
            ["字段", "内容"],
            [
                ["测试对象名称", s1["subject_name"]],
                ["对象标识", f"`{s1['subject_id']}`"],
                [
                    "对象类型",
                    "Agent Memory（自研）"
                    if s1["subject_type"] == "agent_memory"
                    else "竞品",
                ],
                *_mcp_report_rows(s1),
                ["代码仓库", s1["repository"] or "—"],
                *(
                    [["代码分支 / 引用", f"`{s1['ref']}`"]]
                    if s1.get("ref")
                    else []
                ),
                ["被测代码版本", f"`{s1['commit']}`" if s1["commit"] else "—"],
                [
                    "评测工具版本",
                    f"`{s1['kit_commit']}`" if s1["kit_commit"] else "—",
                ],
                ["任务编号", f"`{s1['run_id']}`"],
                ["评测日期", s1["run_date"]],
                [
                    "开始 / 结束时间",
                    f"{s1['started_at'] or '—'} / {s1['finished_at'] or '—'}",
                ],
                ["整轮总耗时（秒）", _fmt_num(s1["total_wall_seconds"], digits=2)],
                *(
                    [
                        [
                            "运行状态",
                            (
                                f"达到时限提前优雅收尾（`time_boxed`，上限 {float(s1['time_limit_seconds']) / 3600.0:.2f}h）"
                                if s1.get("completion_reason") == "time_boxed"
                                and s1.get("time_limit_seconds")
                                else f"达到时限提前优雅收尾（`time_boxed`）"
                                if s1.get("completion_reason") == "time_boxed"
                                else f"`{s1['completion_reason']}`"
                            ),
                        ]
                    ]
                    if s1.get("completion_reason")
                    else []
                ),
                [
                    "评测样本集",
                    f"样本集 `{sel['selection_key'] or '—'}`，共 {sel['dataset_count']} 个数据集（{', '.join(sel['datasets'])}），"
                    f"{sel['history_count']} 份历史（{_fmt_num(sel['event_count'])} 条事件），{sel['question_count']} 道题",
                ],
            ],
        )
    )

    lines.extend(["", "## 2. 配置组", ""])
    lines.extend(
        _md_table(
            ["配置项", "配置值"],
            [
                ["配置组名称", f"`{s2['config_group']}`"],
                ["配置说明", s2["description"] or "—"],
                [
                    "检索深度档位",
                    ", ".join(f"Top {k}" for k in s2["cutoffs"])
                    + f"（主评 Top {s2['primary_cutoff']}）",
                ],
                ["并发数", _fmt_num(s2.get("workers"))],
                [
                    "LLM 模型 / 服务地址",
                    f"`{llm_cfg.get('model', '—')}` @ `{llm_cfg.get('endpoint', '—')}`",
                ],
                [
                    "LLM 推理参数",
                    f"最大输出 Token：{_fmt_num(llm_cfg.get('max_tokens'))} · "
                    f"深度思考：{_fmt_toggle(llm_cfg.get('thinking_enabled'))} · "
                    f"温度：{_fmt_num(llm_cfg.get('temperature'))}",
                ],
                [
                    "Embedding 模型 / 维度",
                    f"`{emb_cfg.get('model', '—')}`（{_fmt_num(emb_cfg.get('dimensions'))} 维，模型版本：`{_fmt_embed_digest(emb_cfg.get('digest'))}`）",
                ],
                ["系统参数", _fmt_system_params(s2.get("system_params"))],
                [
                    "缓存策略",
                    f"LLM：{_fmt_cache_mode(cache_cfg.get('llm_cache_mode'))} · Embedding：{_fmt_cache_mode(cache_cfg.get('embedding_cache_mode'))}",
                ],
                [
                    "方法指纹",
                    f"`{s2['method_fingerprint'] or '—'}`",
                ],
            ],
        )
    )

    lines.extend(
        ["", f"## 3. 每道题的结果与总正确率（主评 Top {s3['primary_cutoff']}）", ""]
    )
    lines.extend(
        _md_table(
            ["总览指标", "数值"],
            [
                [
                    "计划题数 / 成功题数 / 失败 / 阻塞",
                    f"{acc['planned_questions']} / {acc['succeeded_questions']} / {acc['failed_questions']} / {acc['blocked_questions']}",
                ],
                [
                    "总正确率（综合均分 / 已评题）",
                    f"{_fmt_pct(acc['overall_mean_score_percent'])} ({_fmt_num(acc['overall_mean_score'], digits=4)})",
                ],
                [
                    "总正确率（综合均分 / 全部计划题）",
                    f"{_fmt_pct(acc['overall_mean_score_planned_percent'])} ({_fmt_num(acc['overall_mean_score_planned'], digits=4)})",
                ],
                [
                    "对错题正确率（答对 / 对错题总数）",
                    f"{acc['binary_correct']} / {acc['binary_total']} ({_fmt_pct(acc['binary_accuracy_percent'])})",
                ],
                [
                    "按点打分题均分（如 BEAM）",
                    f"{_fmt_num(acc['continuous_mean_score'], digits=4)} ({acc['continuous_count']} 题)",
                ],
            ],
        )
    )
    if len(acc.get("by_cutoff") or []) > 1:
        lines.extend(["", "### 按检索深度汇总", ""])
        lines.extend(
            _md_table(
                [
                    "检索深度",
                    "完成 / 计划",
                    "综合均分（总正确率）",
                    "对错题正确率",
                    "按点打分均分",
                ],
                [
                    [
                        f"Top {row['top_k']}",
                        f"{row['succeeded_questions']}/{row['planned_questions']}",
                        _fmt_pct(row["overall_mean_score_percent"]),
                        f"{row['binary_correct']}/{row['binary_total']} ({_fmt_pct(row['binary_accuracy_percent'])})",
                        _fmt_num(row["continuous_mean_score"], digits=4),
                    ]
                    for row in acc["by_cutoff"]
                ],
            )
        )
    lines.extend(["", "### 按数据集评分汇总", ""])
    lines.extend(
        _md_table(
            ["数据集", "评分指标", "完成 / 计划", "对错题通过", "均分"],
            [
                [
                    row["dataset_name"],
                    _fmt_metric_name(row["metric_name"]),
                    f"{row['succeeded_questions']}/{row['planned_questions']}",
                    f"{row['binary_correct']}/{row['binary_total']}"
                    if row["binary_total"]
                    else "—",
                    _fmt_num(row["mean_score"], digits=4),
                ]
                for row in acc["by_dataset"]
            ],
        )
    )
    diag_sum = s3.get("failure_diagnosis_summary") or {}
    if diag_sum.get("failed_or_imperfect_count") or diag_sum.get(
        "gold_annotated_count"
    ):
        lines.extend(["", "### 错题根因分布", ""])
        recall_note = (
            f"金标证据 Top {s3['primary_cutoff']} 召回率：**{_fmt_pct(diag_sum.get('evidence_recall_at_k_percent'))}**"
            f"（完全命中 {diag_sum.get('gold_full_hit_count', 0)}/{diag_sum.get('gold_annotated_count', 0)} 题）"
            if diag_sum.get("gold_annotated_count")
            else "当前样本集无金标证据标注"
        )
        lines.append(
            f"> 主评 Top {s3['primary_cutoff']} 共 {diag_sum.get('failed_or_imperfect_count', 0)} 道未满分/错题 · {recall_note}"
        )
        lines.append("")
        if diag_sum.get("by_category"):
            lines.extend(
                _md_table(
                    ["错因类别", "题数", "占错题比例", "涉及题目 ID"],
                    [
                        [
                            cat["label"],
                            cat["count"],
                            _fmt_pct(cat["share_percent"]),
                            ", ".join(f"`{qid}`" for qid in cat["query_ids"][:12])
                            + (
                                f" 等共 {len(cat['query_ids'])} 题"
                                if len(cat["query_ids"]) > 12
                                else ""
                            ),
                        ]
                        for cat in diag_sum["by_category"]
                    ],
                )
            )
    detail_md_lines, anchored_q_indices = _render_failed_question_details_md(
        s3["questions"]
    )
    tok_by_key_md: dict[tuple[str, str, int], Mapping[str, Any]] = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s4.get("questions") or ())
        if isinstance(r, Mapping)
    }
    dur_by_key_md: dict[tuple[str, str, int], Mapping[str, Any]] = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s5.get("questions") or ())
        if isinstance(r, Mapping)
    }
    lines.extend(["", "### 每道题统一明细（结果 + 检索耗时 + 用户 E2E + Token 实际/等效）", ""])
    def _fmt_md_ret_cell(drow: Mapping[str, Any]) -> str:
        rm = _row_ret_ms(drow)
        if rm is None:
            return "—"
        parts = []
        ctag = _fmt_ret_cache_tag(drow.get("retrieval_cache_state"))
        if ctag:
            parts.append(ctag)
        if is_finite_number(drow.get("retrieval_local_ms")):
            parts.append(f"本地 {_fmt_num(drow.get('retrieval_local_ms'), digits=1)}ms")
        extra = f"（{' · '.join(parts)}）" if parts else ""
        return f"{_fmt_num(rm, digits=1)}{extra}"

    lines.extend(
        _md_table(
            [
                "#",
                "数据集",
                "题目 ID",
                "题型",
                "Top K",
                "状态",
                "评分指标",
                "得分",
                "结果",
                "召回条数",
                "证据命中",
                "检索耗时 (ms)",
                "用户 E2E (s)",
                "单题查询 Token（实际 / 等效）",
                "单题均摊总 Token（实际 / 等效）",
                "错因定位",
                "错误",
            ],
            [
                (
                    lambda trow, drow: [
                        row["index"],
                        row["dataset_name"],
                        f"`{row['query_id']}`",
                        _fmt_task_family(row["canonical_family"] or row["raw_family"]),
                        row["top_k"],
                        _fmt_question_status(row["status"]),
                        _fmt_metric_name(row["metric_name"]),
                        _fmt_num(row["score"], digits=4),
                        row["result_label"],
                        _fmt_num(row["actual_k"]),
                        _fmt_evidence_hit(row.get("evidence_check")),
                        _fmt_md_ret_cell(drow),
                        _fmt_num(_row_user_e2e_s(drow), digits=2),
                        (
                            _fmt_actual_logical(
                                _tok_actual_val(trow, "query_llm_total_tokens"),
                                _tok_logical_val(
                                    trow,
                                    "query_llm_logical_total_tokens",
                                    "query_llm_total_tokens",
                                ),
                            )
                            if trow
                            else "—"
                        ),
                        (
                            _fmt_actual_logical(
                                _tok_actual_val(trow, "allocated_llm_total_tokens"),
                                _tok_logical_val(
                                    trow,
                                    "allocated_llm_logical_total_tokens",
                                    "allocated_llm_total_tokens",
                                ),
                            )
                            if trow
                            else "—"
                        ),
                        (
                            f"[{(row.get('diagnosis') or {}).get('label', '—')}](#q-{row['index']})"
                            if int(row["index"]) in anchored_q_indices
                            else (row.get("diagnosis") or {}).get("label", "—")
                        ),
                        row["error"] or "—",
                    ]
                )(
                    tok_by_key_md.get((str(row["source_id"]), str(row["query_id"]), int(row["top_k"])), {}),
                    dur_by_key_md.get((str(row["source_id"]), str(row["query_id"]), int(row["top_k"])), {}),
                )
                for row in s3["questions"]
            ],
        )
    )
    lines.extend(detail_md_lines)

    lines.extend(
        [
            "",
            "## 4. 每道题的 Token 消耗（分阶段）",
            "",
            f"> {s4['accounting_note']}",
            "",
        ]
    )
    tot = s4["totals_by_stage"]
    lines.extend(["### 分阶段 Token 汇总", ""])
    lines.extend(
        _md_table(
            [
                "阶段",
                "实际调用次数",
                "输入 Token",
                "输出 Token",
                "LLM 实际消耗 Token",
                "LLM 含缓存等效 Token",
                "Embedding Token",
            ],
            [
                [
                    label,
                    _fmt_num(tot[key]["upstream_requests"]),
                    _fmt_num(tot[key]["prompt_tokens"]),
                    _fmt_num(tot[key]["completion_tokens"]),
                    _fmt_num(tot[key]["total_tokens"]),
                    _fmt_num(tot[key]["logical_total_tokens"]),
                    _fmt_num(tot[key]["embedding_tokens"]),
                ]
                for key, label in (
                    ("history_build", "记忆构建"),
                    ("retrieval", "记忆检索"),
                    ("answer", "答案生成"),
                    ("judge", "自动判分"),
                )
            ]
            + [
                [
                    "合计（LLM + Embedding）",
                    f"{_fmt_num(tot['all_llm']['upstream_requests'])} + {_fmt_num(tot['all_embedding']['upstream_requests'])}",
                    _fmt_num(tot["all_llm"]["prompt_tokens"]),
                    _fmt_num(tot["all_llm"]["completion_tokens"]),
                    _fmt_num(tot["all_llm"]["total_tokens"]),
                    _fmt_num(tot["all_llm"]["logical_total_tokens"]),
                    _fmt_num(tot["all_embedding"]["total_tokens"]),
                ]
            ],
        )
    )
    top_tok_rows_md = sorted(
        s4["questions"],
        key=_top_token_sort_key,
        reverse=True,
    )[:10]
    lines.extend(
        [
            "",
            f"### Top {len(top_tok_rows_md)} 最高 Token 消耗题目（按单题查询含缓存等效 Token 排序；完整逐题见第 3 节统一明细表及 `daily_eval_report.json`）",
            "",
        ]
    )
    lines.extend(
        _md_table(
            [
                "数据集",
                "题目 ID",
                "Top K",
                "同历史题数",
                "记忆构建均摊（实际 / 等效）",
                "记忆检索（实际 / 等效）",
                "答案生成（实际 / 等效）",
                "自动判分（实际 / 等效）",
                "单题查询 Token（实际 / 等效）",
                "单题均摊总 Token（实际 / 等效）",
                "均摊 Embedding",
            ],
            [
                [
                    row["dataset_name"],
                    f"`{row['query_id']}`",
                    row["top_k"],
                    row["history_shared_by"],
                    _fmt_actual_logical(
                        _tok_actual_val(row["stages"]["history_build_allocated"]),
                        _tok_logical_val(row["stages"]["history_build_allocated"]),
                    ),
                    _fmt_actual_logical(
                        _tok_actual_val(row["stages"]["retrieval"]),
                        _tok_logical_val(row["stages"]["retrieval"]),
                    ),
                    _fmt_actual_logical(
                        _tok_actual_val(row["stages"]["answer"]),
                        _tok_logical_val(row["stages"]["answer"]),
                    ),
                    _fmt_actual_logical(
                        _tok_actual_val(row["stages"]["judge"]),
                        _tok_logical_val(row["stages"]["judge"]),
                    ),
                    _fmt_actual_logical(
                        _tok_actual_val(row, "query_llm_total_tokens"),
                        _tok_logical_val(
                            row,
                            "query_llm_logical_total_tokens",
                            "query_llm_total_tokens",
                        ),
                    ),
                    _fmt_actual_logical(
                        _tok_actual_val(row, "allocated_llm_total_tokens"),
                        _tok_logical_val(
                            row,
                            "allocated_llm_logical_total_tokens",
                            "allocated_llm_total_tokens",
                        ),
                    ),
                    _fmt_num(row["allocated_embedding_tokens"]),
                ]
                for row in top_tok_rows_md
            ],
        )
    )

    lines.extend(
        ["", "## 5. 每道题的执行时间（分阶段）", "", f"> {s5['accounting_note']}", ""]
    )
    dur_sum = s5["summary"]["by_stage_seconds"]
    lp = s5.get("latency_profile") if isinstance(s5.get("latency_profile"), Mapping) else {}
    lines.extend(["### 分阶段耗时统计（秒）", ""])
    stage_rows_md = [
        [
            label,
            dur_sum[key]["count"],
            _fmt_num(dur_sum[key]["total"], digits=2),
            _fmt_num(dur_sum[key]["mean"], digits=2),
            _fmt_num(dur_sum[key]["p50"], digits=2),
            _fmt_num(dur_sum[key]["p90"], digits=2),
            _fmt_num(dur_sum[key].get("p95"), digits=2),
            _fmt_num(dur_sum[key].get("p99"), digits=2),
            _fmt_num(dur_sum[key]["max"], digits=2),
        ]
        for key, label in (
            ("history_build", "记忆构建（按历史）"),
            ("retrieval", "记忆检索"),
            ("answer", "答案生成"),
            ("user_e2e", "用户侧 E2E（检索+作答，不含判分）"),
            ("judge", "自动判分"),
            ("query_total", "单题评测总计"),
        )
        if key in dur_sum
    ]
    lines.extend(
        _md_table(
            [
                "阶段",
                "样本数",
                "累计（秒）",
                "均值（秒）",
                "P50（秒）",
                "P90（秒）",
                "P95（秒）",
                "P99（秒）",
                "最大（秒）",
            ],
            stage_rows_md,
        )
    )
    if lp:
        lw = lp.get("write") or {}
        lr = lp.get("retrieval") or {}
        le = lp.get("user_e2e") or {}
        lb = lp.get("benchmark_wall") or {}
        w_mode = lw.get("write_mode", "sync")
        w_gran = lw.get("write_granularity", "turn")
        w_mode_txt = "异步抽取" if w_mode == "async" else "同步写入"
        w_gran_txt = "按批均摊" if w_gran == "batch" else "逐条"
        lines.extend(["", "### 性能画像：写入 / 检索 / 用户侧 E2E（冷暖与同步/异步拆解）", ""])
        prof_rows_md: list[list[Any]] = [
            [
                f"写入接口返回 ({w_mode_txt}/{w_gran_txt})",
                (lw.get("add_ack_ms") or {}).get("count", 0),
                _fmt_num((lw.get("add_ack_ms") or {}).get("mean"), digits=1) + " ms",
                _fmt_num((lw.get("add_ack_ms") or {}).get("p50"), digits=1) + " ms",
                _fmt_num((lw.get("add_ack_ms") or {}).get("p95"), digits=1) + " ms",
                _fmt_num((lw.get("add_ack_ms") or {}).get("p99"), digits=1) + " ms",
                f"首条 P50 {_fmt_num((lw.get('first_turn_ack_ms') or {}).get('p50'), digits=1)} ms · 稳态 P50 {_fmt_num((lw.get('steady_turn_ack_ms') or {}).get('p50'), digits=1)} ms",
            ],
            [
                "写入端到端就绪均摊（含后台排空）",
                lw.get("turns_count", 0),
                _fmt_num(lw.get("weighted_effective_turn_ms"), digits=1) + " ms",
                _fmt_num((lw.get("effective_turn_ms") or {}).get("p50"), digits=1) + " ms",
                _fmt_num((lw.get("effective_turn_ms") or {}).get("p95"), digits=1) + " ms",
                _fmt_num((lw.get("effective_turn_ms") or {}).get("p99"), digits=1) + " ms",
                (
                    f"吞吐 {_fmt_num(lw.get('overall_turns_per_second'), digits=2)} turns/s"
                    + (
                        f" · 后台排空累计 {_fmt_num((lw.get('async_drain_ms') or {}).get('total', 0) / 1000.0, digits=1)}s"
                        if w_mode == "async"
                        else ""
                    )
                ),
            ],
            [
                "检索总耗时（去限流净值）",
                (lr.get("net_ms") or {}).get("count", 0),
                _fmt_num((lr.get("net_ms") or {}).get("mean"), digits=1) + " ms",
                _fmt_num((lr.get("net_ms") or {}).get("p50"), digits=1) + " ms",
                _fmt_num((lr.get("net_ms") or {}).get("p95"), digits=1) + " ms",
                _fmt_num((lr.get("net_ms") or {}).get("p99"), digits=1) + " ms",
                f"冷请求 {lr.get('cold_count', 0)} · 暖缓存 {lr.get('warm_count', 0)}（冷占比 {_fmt_pct(lr.get('cold_ratio_percent'))}）",
            ],
            [
                "检索本地引擎耗时（ES/Milvus/排序）",
                (lr.get("local_engine_ms") or {}).get("count", 0),
                _fmt_num((lr.get("local_engine_ms") or {}).get("mean"), digits=1) + " ms",
                _fmt_num((lr.get("local_engine_ms") or {}).get("p50"), digits=1) + " ms",
                _fmt_num((lr.get("local_engine_ms") or {}).get("p95"), digits=1) + " ms",
                _fmt_num((lr.get("local_engine_ms") or {}).get("p99"), digits=1) + " ms",
                f"冷 P95 {_fmt_num((lr.get('cold_ms') or {}).get('p95'), digits=1)} ms · 暖 P95 {_fmt_num((lr.get('warm_ms') or {}).get('p95'), digits=1)} ms",
            ],
            [
                "用户侧 E2E（检索+作答，不含判分）",
                (le.get("net_seconds") or {}).get("count", 0),
                _fmt_num((le.get("net_seconds") or {}).get("mean"), digits=2) + " s",
                _fmt_num((le.get("net_seconds") or {}).get("p50"), digits=2) + " s",
                _fmt_num((le.get("net_seconds") or {}).get("p95"), digits=2) + " s",
                _fmt_num((le.get("net_seconds") or {}).get("p99"), digits=2) + " s",
                f"冷作答 E2E P50/P95 {_fmt_num((le.get('cold_answer_seconds') or {}).get('p50'), digits=2)}/{_fmt_num((le.get('cold_answer_seconds') or {}).get('p95'), digits=2)} s · 吞吐 {_fmt_num(lb.get('effective_qpm'), digits=2)} 题/分",
            ],
        ]
        lines.extend(
            _md_table(
                ["性能维度", "样本数", "均值", "P50", "P95", "P99", "关键拆解"],
                prof_rows_md,
            )
        )
    top_slow_rows_md = sorted(
        s5["questions"],
        key=lambda r: _row_ret_ms(r) if _row_ret_ms(r) is not None else -1.0,
        reverse=True,
    )[:10]
    lines.extend(
        [
            "",
            f"### Top {len(top_slow_rows_md)} 最慢检索题目（完整逐题耗时见第 3 节统一明细表及 `daily_eval_report.json`）",
            "",
        ]
    )
    lines.extend(
        _md_table(
            [
                "题目 ID",
                "数据集",
                "Top K",
                "检索耗时（ms）",
                "本地引擎（ms）",
                "检索冷暖",
                "答案生成（秒）",
                "用户 E2E（秒）",
                "自动判分（秒）",
                "记忆构建（均摊，秒）",
            ],
            [
                [
                    f"`{row['query_id']}`",
                    row["dataset_name"],
                    row["top_k"],
                    _fmt_num(_row_ret_ms(row), digits=1),
                    _fmt_num(row.get("retrieval_local_ms"), digits=1),
                    _fmt_ret_cache_label(row.get("retrieval_cache_state")),
                    _fmt_num(row["stages_seconds"]["answer"], digits=2),
                    _fmt_num(_row_user_e2e_s(row), digits=2),
                    _fmt_num(row["stages_seconds"]["judge"], digits=2),
                    _fmt_num(row["stages_seconds"]["history_build_allocated"], digits=2),
                ]
                for row in top_slow_rows_md
            ],
        )
    )

    lines.extend(["", "## 6. LLM 缓存与 Embedding 缓存命中率统计", ""])
    lc = s6["llm_cache"]
    ec = s6["embedding_cache"]
    lines.extend(
        _md_table(
            [
                "缓存类型",
                "缓存查询数",
                "命中数",
                "未命中数",
                "跳过缓存",
                "命中率",
                "实际调用次数",
                "节省量",
            ],
            [
                [
                    "LLM 响应缓存（按请求）",
                    _fmt_num(lc["lookups"]),
                    _fmt_num(lc["hits"]),
                    _fmt_num(lc["misses"]),
                    _fmt_num(lc["bypass"]),
                    _fmt_pct(lc["hit_rate_percent"]),
                    _fmt_num(lc["upstream_requests"]),
                    f"节省 {_fmt_num(lc['saved_requests'])} 次请求 / {_fmt_num(lc['saved_tokens'])} Token",
                ],
                [
                    "Embedding 向量缓存（按文本条数）",
                    _fmt_num(ec["item_lookups"]),
                    _fmt_num(ec["item_hits"]),
                    _fmt_num(ec["item_misses"]),
                    _fmt_num(ec["item_bypass"]),
                    _fmt_pct(ec["item_hit_rate_percent"]),
                    f"{_fmt_num(ec['upstream_requests'])} 批 / {_fmt_num(ec['upstream_items'])} 条",
                    f"节省 {_fmt_num(ec['saved_items'])} 条文本向量化",
                ],
                [
                    "Embedding 向量缓存（按整批命中）",
                    _fmt_num(ec["batch_lookups"]),
                    _fmt_num(ec["fully_cached_batches"]),
                    _fmt_num(ec["batch_lookups"] - ec["fully_cached_batches"]),
                    "—",
                    _fmt_pct(ec["batch_full_hit_rate_percent"]),
                    _fmt_num(ec["upstream_requests"]),
                    f"部分命中 {_fmt_num(ec['partially_cached_batches'])} 批",
                ],
            ],
        )
    )

    lines.extend(["", "### LLM 缓存分阶段统计", ""])
    lines.extend(
        _md_table(
            [
                "阶段",
                "缓存查询数",
                "命中数",
                "未命中",
                "跳过缓存",
                "命中率",
                "实际调用次数",
                "节省 Token",
            ],
            [
                [
                    _fmt_llm_stage(stage),
                    _fmt_num(b["lookups"]),
                    _fmt_num(b["hits"]),
                    _fmt_num(b["misses"]),
                    _fmt_num(b["bypass"]),
                    _fmt_pct(b["hit_rate_percent"]),
                    _fmt_num(b["upstream_requests"]),
                    _fmt_num(b["saved_tokens"]),
                ]
                for stage, b in sorted(lc["by_stage"].items())
                if b["requests"] > 0
            ]
            or [["—", "0", "0", "0", "0", "—", "0", "0"]],
        )
    )

    lines.extend(["", "### 按执行阶段统计（LLM + Embedding）", ""])
    lines.extend(
        _md_table(
            [
                "执行阶段",
                "LLM 命中 / 查询",
                "LLM 命中率",
                "Embedding 命中 / 查询（条）",
                "Embedding 命中率",
            ],
            [
                [
                    phase_label,
                    f"{_fmt_num(lc['by_phase'][phase]['hits'])} / {_fmt_num(lc['by_phase'][phase]['lookups'])}",
                    _fmt_pct(lc["by_phase"][phase]["hit_rate_percent"]),
                    f"{_fmt_num(ec['by_phase'][phase]['item_hits'])} / {_fmt_num(ec['by_phase'][phase]['item_lookups'])}",
                    _fmt_pct(ec["by_phase"][phase]["item_hit_rate_percent"]),
                ]
                for phase, phase_label in (
                    ("history_build", "记忆构建阶段"),
                    ("query_eval", "题目评测阶段"),
                )
            ],
        )
    )
    lines.append("")
    return "\n".join(lines)


def _config_name(group):
    ref = (group.get("profile_metadata") or {}).get("config_snapshot") or {}
    return ref.get("name") or group["config_group"]


@dataclass(frozen=True)
class _ConfigGroupLink:
    name: str
    suffix: str = ""

    def html(self) -> str:
        return (f'<a href="{CONFIG_FILENAME}" target="_blank" rel="noopener noreferrer">'
                f'{escape(self.name)}</a>{escape(self.suffix)}')


def _html_value(value: Any) -> str:
    return value.html() if isinstance(value, _ConfigGroupLink) else escape(str(value))


def _html_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    col_classes: Sequence[str] | None = None,
    table_class: str = "",
) -> str:
    head_parts = []
    for idx, h in enumerate(headers):
        cls = (
            col_classes[idx]
            if col_classes and idx < len(col_classes) and col_classes[idx]
            else ""
        )
        cls_attr = f' class="{cls}"' if cls else ""
        label_html = "<br>".join(escape(part) for part in str(h).split("\n"))
        head_parts.append(f"<th{cls_attr}>{label_html}</th>")
    head = "".join(head_parts)
    body_parts = []
    for row in rows:
        tds = []
        for idx, c in enumerate(row):
            cls = (
                col_classes[idx]
                if col_classes and idx < len(col_classes) and col_classes[idx]
                else ""
            )
            cls_attr = f' class="{cls}"' if cls else ""
            tds.append(f"<td{cls_attr}>{_html_value(c)}</td>")
        body_parts.append("<tr>" + "".join(tds) + "</tr>")
    tbl_cls = f' class="{table_class}"' if table_class else ""
    return f'<div class="scroll"><table{tbl_cls}><thead><tr>{head}</tr></thead><tbody>{"".join(body_parts)}</tbody></table></div>'


def _html_table_raw(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _status_badge_html(status: Any) -> str:
    raw = str(status or "").strip()
    label = _fmt_question_status(raw)
    cls = (
        "pass"
        if raw == "succeeded"
        else ("fail" if raw in {"failed", "blocked"} else "neutral")
    )
    return f'<span class="badge {cls}">{escape(label)}</span>'


def _result_badge_html(
    label: Any,
    *,
    score: Any = None,
    status: Any = None,
) -> str:
    text = str(label or "—").strip()
    if text == "对":
        return '<span class="badge pass">对</span>'
    if text == "错":
        return '<span class="badge fail">错</span>'
    if text in {"—", ""}:
        return "—"
    raw_status = str(status or "").strip()
    if text.startswith("未完成(") or (raw_status and raw_status != "succeeded"):
        cls = (
            "fail"
            if (
                raw_status in {"failed", "blocked"}
                or "(failed)" in text
                or "(blocked)" in text
            )
            else "warn"
        )
        return f'<span class="badge {cls}">{escape(text)}</span>'
    num: float | None = None
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        num = float(score)
    else:
        try:
            num = float(text)
        except ValueError:
            num = None
    if num is not None:
        if not math.isfinite(num):
            return f'<span class="badge fail" title="异常分值">{escape(text)}</span>'
        formatted = f"{num:.3f}"
        if num >= 1.0 - 1e-6:
            return (
                f'<span class="badge pass" title="连续评分满分（{escape(formatted)}）">'
                f"满分 {escape(formatted)}</span>"
            )
        if num > 1e-6:
            return (
                f'<span class="badge warn" title="连续评分部分得分（{escape(formatted)}）">'
                f"部分 {escape(formatted)}</span>"
            )
        if num < -1e-6:
            return (
                f'<span class="badge fail" title="连续评分负相关/未通过（{escape(formatted)}）">'
                f"负分 {escape(formatted)}</span>"
            )
        return (
            f'<span class="badge fail" title="连续评分零分（{escape(formatted)}）">'
            f"零分 {escape(formatted)}</span>"
        )
    return f'<span class="badge neutral">{escape(text)}</span>'


def _diagnosis_badge_html(diag: Mapping[str, Any] | None) -> str:
    if not isinstance(diag, Mapping) or not diag.get("code"):
        return "—"
    code = str(diag["code"])
    label = str(diag.get("label") or code)
    tone = failure_tone(code)
    return f'<span class="badge {tone}">{escape(label)}</span>'


def _fmt_ret_cache_tag(state: Any) -> str:
    s = str(state or "").strip()
    if s == "cold":
        return "冷"
    if s == "warm":
        return "暖"
    if s == "local_only":
        return "本地"
    return ""


def _fmt_ret_cache_label(state: Any) -> str:
    s = str(state or "").strip()
    if s == "cold":
        return "冷请求"
    if s == "warm":
        return "命中缓存"
    if s == "local_only":
        return "纯本地"
    return "未知"


def _row_ret_ms(drow: Mapping[str, Any] | None) -> float | None:
    if not isinstance(drow, Mapping):
        return None
    if is_finite_number(drow.get("retrieval_ms")):
        return float(drow["retrieval_ms"])
    st = drow.get("stages_seconds") if isinstance(drow.get("stages_seconds"), Mapping) else {}
    if is_finite_number(st.get("retrieval")):
        return float(st["retrieval"]) * 1000.0
    return None


def _row_user_e2e_s(drow: Mapping[str, Any] | None) -> float | None:
    if not isinstance(drow, Mapping):
        return None
    if is_finite_number(drow.get("user_e2e_seconds")):
        return float(drow["user_e2e_seconds"])
    st = drow.get("stages_seconds") if isinstance(drow.get("stages_seconds"), Mapping) else {}
    if is_finite_number(st.get("retrieval")) and is_finite_number(st.get("answer")):
        return float(st["retrieval"]) + float(st["answer"])
    return None


def _tok_logical_val(
    mapping: Mapping[str, Any] | None,
    logical_key: str = "logical_total_tokens",
    fallback_key: str = "total_tokens",
) -> float:
    if not isinstance(mapping, Mapping):
        return 0.0
    if is_finite_number(mapping.get(logical_key)):
        return float(mapping[logical_key])
    if is_finite_number(mapping.get(fallback_key)):
        return float(mapping[fallback_key])
    return 0.0


def _tok_actual_val(
    mapping: Mapping[str, Any] | None,
    key: str = "total_tokens",
) -> float:
    if not isinstance(mapping, Mapping):
        return 0.0
    if is_finite_number(mapping.get(key)):
        return float(mapping[key])
    return 0.0


def _fmt_actual_logical(actual: Any, logical: Any) -> str:
    return f"{_fmt_num(actual)} / {_fmt_num(logical)}"


def _top_token_sort_key(row: Mapping[str, Any]) -> tuple[float, float, float, float]:
    return (
        _tok_logical_val(
            row, "query_llm_logical_total_tokens", "query_llm_total_tokens"
        ),
        _tok_actual_val(row, "query_llm_total_tokens"),
        _tok_logical_val(
            row, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"
        ),
        _tok_actual_val(row, "allocated_llm_total_tokens"),
    )


def _render_question_detail_body_html(
    q: Mapping[str, Any],
    *,
    tok_row: Mapping[str, Any] | None = None,
    dur_row: Mapping[str, Any] | None = None,
) -> str:
    """Render the inline detail body (latency/token strip + root cause + evidence) for one question."""
    diag = q.get("diagnosis") or {}
    diag_code = str(diag.get("code") or "")
    is_failed = bool(diag_code and diag_code != "passed")
    ev = q.get("evidence_check") or {}
    q_text = str(q.get("question") or "")
    refs = q.get("reference_answers") or []
    rubrics = q.get("rubric_items") or []
    perf_rows_html: list[str] = []
    if isinstance(dur_row, Mapping):
        st = dur_row.get("stages_seconds") if isinstance(dur_row.get("stages_seconds"), Mapping) else {}
        ret_ms = _row_ret_ms(dur_row)
        loc_ms = dur_row.get("retrieval_local_ms")
        c_label = _fmt_ret_cache_label(dur_row.get("retrieval_cache_state"))
        ret_extra = [c_label]
        if is_finite_number(loc_ms):
            ret_extra.append(f"本地引擎 {_fmt_num(loc_ms, digits=1)} ms")
        ret_note = f"（{' · '.join(ret_extra)}）"
        dur_items = [
            '<span class="q-perf-label">耗时</span>',
            f"<span>检索耗时 <strong>{_fmt_num(ret_ms, digits=1)} ms</strong>{escape(ret_note)}</span>",
            f"<span>答案生成 <strong>{_fmt_num(st.get('answer'), digits=2)} s</strong></span>",
            f"<span>用户 E2E <strong>{_fmt_num(_row_user_e2e_s(dur_row), digits=2)} s</strong></span>",
            f"<span>自动判分 <strong>{_fmt_num(st.get('judge'), digits=2)} s</strong></span>",
            f"<span>单题评测总计 <strong>{_fmt_num(dur_row.get('query_total_seconds') if dur_row.get('query_total_seconds') is not None else st.get('query_total'), digits=2)} s</strong></span>",
            (
                f"<span>记忆构建均摊 <strong>{_fmt_num(st.get('history_build_allocated'), digits=2)} s</strong>"
                f"（原始 {_fmt_num(st.get('history_build_raw'), digits=2)} s / {escape(str(dur_row.get('history_shared_by', 1)))} 题共享）</span>"
            ),
        ]
        perf_rows_html.append(f'<div class="q-perf-row">{"".join(dur_items)}</div>')
    if isinstance(tok_row, Mapping):
        tst = tok_row.get("stages") if isinstance(tok_row.get("stages"), Mapping) else {}
        h_raw_s = tst.get("history_build_raw") if isinstance(tst.get("history_build_raw"), Mapping) else {}
        h_alloc_s = tst.get("history_build_allocated") if isinstance(tst.get("history_build_allocated"), Mapping) else {}
        r_s = tst.get("retrieval") if isinstance(tst.get("retrieval"), Mapping) else {}
        a_s = tst.get("answer") if isinstance(tst.get("answer"), Mapping) else {}
        j_s = tst.get("judge") if isinstance(tst.get("judge"), Mapping) else {}
        q_act = _tok_actual_val(tok_row, "query_llm_total_tokens")
        q_log = _tok_logical_val(
            tok_row, "query_llm_logical_total_tokens", "query_llm_total_tokens"
        )
        al_act = _tok_actual_val(tok_row, "allocated_llm_total_tokens")
        al_log = _tok_logical_val(
            tok_row, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"
        )
        tok_items = [
            '<span class="q-perf-label">Token（实际 / 含缓存等效）</span>',
            (
                f"<span>单题查询 <strong>{escape(_fmt_actual_logical(q_act, q_log))}</strong>"
                f"（检索 {escape(_fmt_actual_logical(_tok_actual_val(r_s), _tok_logical_val(r_s)))}"
                f" · 作答 {escape(_fmt_actual_logical(_tok_actual_val(a_s), _tok_logical_val(a_s)))}"
                f" · 判分 {escape(_fmt_actual_logical(_tok_actual_val(j_s), _tok_logical_val(j_s)))}）</span>"
            ),
            (
                f"<span>记忆构建均摊 <strong>{escape(_fmt_actual_logical(_tok_actual_val(h_alloc_s), _tok_logical_val(h_alloc_s)))}</strong>"
                f"（原始 {escape(_fmt_actual_logical(_tok_actual_val(h_raw_s), _tok_logical_val(h_raw_s)))}）</span>"
            ),
            f"<span>单题均摊总计 <strong>{escape(_fmt_actual_logical(al_act, al_log))}</strong></span>",
            f"<span>均摊 Embedding <strong>{_fmt_num(tok_row.get('allocated_embedding_tokens'))}</strong></span>",
        ]
        perf_rows_html.append(f'<div class="q-perf-row">{"".join(tok_items)}</div>')
    perf_strip_html = (
        f'<div class="q-perf-strip">{"".join(perf_rows_html)}</div>' if perf_rows_html else ""
    )
    q_time_tag = (
        f' <span class="muted">（{_question_time_label(str(q.get("source_id") or ""))}：<code>{escape(str(q["question_time"]))}</code>）</span>'
        if q.get("question_time")
        else ""
    )
    kv_rows = [
        f"<div class='kv-row'><div class='kv-k'>题干</div><div class='kv-v'>{escape(q_text or '—')}{q_time_tag}</div></div>",
    ]
    if refs:
        kv_rows.append(
            f"<div class='kv-row'><div class='kv-k'>标准答案</div><div class='kv-v'><strong>{escape(' / '.join(refs))}</strong></div></div>"
        )
    if rubrics:
        rubric_li = "".join(f"<li>{escape(str(r))}</li>" for r in rubrics)
        kv_rows.append(
            f"<div class='kv-row'><div class='kv-k'>评分要点</div><div class='kv-v'><ul class='compact-list'>{rubric_li}</ul></div></div>"
        )
    raw_ans = str(q.get("model_answer") or "")
    final_ans, has_cot = _extract_final_answer(raw_ans)
    if final_ans:
        kv_rows.append(
            f"<div class='kv-row'><div class='kv-k'>模型最终答案</div><div class='kv-v'>{_render_inline_bold_html(final_ans)}</div></div>"
        )
    if q.get("error"):
        kv_rows.append(
            f"<div class='kv-row'><div class='kv-k'>运行报错</div><div class='kv-v'><code>{escape(str(q['error']))}</code></div></div>"
        )
    if q.get("judge_rationale"):
        kv_rows.append(
            f"<div class='kv-row'><div class='kv-k'>判分理由</div><div class='kv-v'>{escape(str(q['judge_rationale']))}</div></div>"
        )
    if raw_ans and has_cot:
        kv_rows.append(
            f"<div class='kv-row'><div class='kv-k'>推理过程</div><div class='kv-v'>"
            f"<details class='sub-details' style='margin-top:0'><summary>展开查看完整作答推理（{len(raw_ans)} 字）</summary>"
            f"<pre class='ans' style='margin-top:6px'>{escape(raw_ans)}</pre></details>"
            f"</div></div>"
        )

    gold_html = ""
    gold_items = ev.get("gold_items") or []
    if gold_items:
        gold_rows = []
        for g in gold_items:
            store_cell = (
                '<span class="badge pass">已入库</span>'
                if g.get("persisted_in_store") is True
                else (
                    '<span class="badge fail">未落库</span>'
                    if g.get("persisted_in_store") is False
                    else "—"
                )
            )
            if g.get("retrieved_in_top_k"):
                rank_cell = f'<span class="badge pass">第 {escape(str(g["retrieved_rank"]))} 位</span>'
                if g.get("timestamp") and g.get("retrieved_content_has_date") is False:
                    rank_cell += ' <span class="badge warn">文本缺日期</span>'
            else:
                rank_cell = '<span class="badge fail">未命中</span>'
            raw_gold_text = str(g.get("text") or "")
            text_html = escape(raw_gold_text or "—")
            snippets = g.get("persisted_snippets") or []
            if snippets:
                sn_parts_list: list[str] = []
                for s in snippets:
                    sn_ts = escape(str(s.get("timestamp") or "无时间"))
                    sn_content = str(s.get("content") or "")
                    if _texts_identical_ignoring_ws(raw_gold_text, sn_content):
                        sn_parts_list.append(
                            f"<div class='snippet snippet-same'>落库记忆与原始对话一致（时间：<code>{sn_ts}</code>）</div>"
                        )
                    else:
                        sn_parts_list.append(
                            f"<div class='snippet'>落库记忆（<code>{sn_ts}</code>）：{escape(sn_content)}</div>"
                        )
                text_html += "".join(sn_parts_list)
            gold_rows.append(
                [
                    f"<code>{escape(str(g.get('event_id') or g.get('session_id') or '—'))}</code>",
                    escape(str(g.get("timestamp") or "—")),
                    store_cell,
                    rank_cell,
                    text_html,
                ]
            )
        gold_html = "<h4>标准证据核查</h4>" + _html_table_raw(
            [
                "证据标识",
                "原始时间",
                "入库状态",
                "Top K 命中",
                "原始对话 / 落库记忆",
            ],
            gold_rows,
        )

    ctx_html = ""
    ctxs = q.get("retrieved_contexts") or []
    if ctxs:
        try:
            max_html_ctx_chars = int(
                os.getenv("MINI8_HTML_MAX_CONTEXT_CHARS", "4000") or "4000"
            )
        except ValueError:
            max_html_ctx_chars = 4000
        ctx_trs = []
        for c in ctxs:
            is_gold = bool(c.get("is_gold"))
            row_cls = ' class="gold-hit"' if is_gold else ""
            gold_tag = (
                '<span class="badge pass">★ 金标</span>' if is_gold else "—"
            )
            raw_content = str(c.get("content") or "—")
            if (
                not is_gold
                and max_html_ctx_chars > 0
                and len(raw_content) > max_html_ctx_chars
            ):
                raw_content = (
                    raw_content[:max_html_ctx_chars]
                    + f" ... [已截断，原文共 {len(raw_content)} 字符，完整文本见 daily_eval_report.json]"
                )
            ctx_trs.append(
                f"<tr{row_cls}>"
                f'<td class="num">{escape(str(c.get("rank", "—")))}</td>'
                f'<td class="col-nowrap">{gold_tag}</td>'
                f'<td class="num">{escape(_fmt_num(c.get("score"), digits=4))}</td>'
                f'<td class="col-nowrap"><code>{escape(str(c.get("timestamp") or "—"))}</code></td>'
                f"<td>{escape(raw_content)}</td>"
                f"</tr>"
            )
        ctx_html = (
            f"<details class='sub-details'>"
            f"<summary>展开查看实际召回片段（共保留 {len(ctxs)} 条 / 实际召回 {escape(_fmt_num(q.get('actual_k')))} 条，绿色高亮为金标命中）</summary>"
            f"<div class='scroll'><table><thead><tr>"
            f'<th class="num">排名</th><th class="col-nowrap">金标</th><th class="num">分数</th><th class="col-nowrap">元数据时间</th><th>送入作答模型的实际文本</th>'
            f"</tr></thead><tbody>{''.join(ctx_trs)}</tbody></table></div>"
            f"</details>"
        )

    reason_html = (
        f'<div class="diag-reason"><strong>根因判定：</strong>{_diagnosis_badge_html(diag)} {escape(str(diag.get("reason") or "—"))}</div>'
        if is_failed
        else ""
    )
    mem_slot_html = (
        f'<div class="q-mem-links" data-qid="{escape(str(q.get("query_id") or ""))}" '
        f'data-hid="{escape(str(q.get("history_id") or ""))}" hidden></div>'
        if q.get("history_id")
        else ""
    )
    return (
        f'<div class="diag-body">'
        f"{perf_strip_html}"
        f"{mem_slot_html}"
        f"{reason_html}"
        f'<div class="kv-grid">{"".join(kv_rows)}</div>'
        f"{gold_html}{ctx_html}"
        f"</div>"
    )


def _short_repo_label(repo_url: str) -> str:
    raw = str(repo_url or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"^https?://[^/]+/", "", raw)
    cleaned = re.sub(r"^git@[^:]+:", "", cleaned)
    cleaned = re.sub(r"\.git$", "", cleaned).strip("/")
    return cleaned or raw


def _format_code_source_label(s1: Mapping[str, Any]) -> tuple[str, str]:
    """Return (short_badge_text, full_meta_text) for repo + branch/PR + short commit."""
    repo_url = str(s1.get("sut_repo") or s1.get("repository") or "").strip()
    repo_label = _short_repo_label(repo_url)
    ref = str(s1.get("ref") or s1.get("sut_branch") or "").strip()
    if not ref and s1.get("sut_mr"):
        ref = f"PR#{s1['sut_mr']}"
    commit = str(s1.get("commit") or "").strip()
    short_commit = commit[:8] if commit else ""
    badge = ""
    if repo_label and ref:
        badge = f"{repo_label} @ {ref}"
    elif ref:
        badge = ref
    elif repo_label:
        badge = repo_label
    meta = badge
    if short_commit:
        meta = f"{meta} ({short_commit})" if meta else short_commit
    return badge, meta


def render_daily_report_html(report: Mapping[str, Any]) -> str:
    """Render the self-contained 6-section HTML daily evaluation report."""
    s1 = report["1_test_subject"]
    s2 = report["2_config_group"]
    s3 = report["3_question_results_and_accuracy"]
    s4 = report["4_question_token_usage_by_stage"]
    s5 = report["5_question_duration_by_stage"]
    s6 = report["6_cache_hit_rate_stats"]
    acc = s3["overall_accuracy"]
    tot = s4["totals_by_stage"]
    dur_sum = s5["summary"]["by_stage_seconds"]
    lc = s6["llm_cache"]
    ec = s6["embedding_cache"]
    sel = s1["selection"]
    llm_cfg = s2.get("llm") or {}
    emb_cfg = s2.get("embedding") or {}
    cache_cfg = s2.get("cache_policy") or {}
    code_source_badge, code_source_meta = _format_code_source_label(s1)

    subject_sub_base = (
        ("MCP 独立服务" if s1.get("access_mode") == "mcp" else "SDK 进程内调用")
        if s1["subject_type"] == "agent_memory"
        else "竞品"
    )
    subject_sub = (
        f"{subject_sub_base} · {s1['ref']}"
        if s1.get("ref")
        else subject_sub_base
    )
    cards = [
        (
            "测试对象",
            s1["subject_name"],
            subject_sub,
        ),
        ("配置组", _ConfigGroupLink(_config_name(s2)), f"主评 Top {s2['primary_cutoff']}"),
        (
            "总正确率（均分）",
            _fmt_pct(acc["overall_mean_score_percent"]),
            f"对错题 {acc['binary_correct']}/{acc['binary_total']} · 完成 {acc['succeeded_questions']}/{acc['planned_questions']}",
        ),
        (
            "LLM 实际消耗 Token",
            _fmt_num(tot["all_llm"]["total_tokens"]),
            f"含缓存等效 {_fmt_num(tot['all_llm']['logical_total_tokens'])} · Embedding {_fmt_num(tot['all_embedding']['total_tokens'])}",
        ),
        (
            "整轮总耗时",
            f"{_fmt_num(s1['total_wall_seconds'], digits=2)} 秒",
            (
                f"已达时限提前收尾（time_boxed · 上限 {float(s1['time_limit_seconds']) / 3600.0:.2f}h）"
                if s1.get("completion_reason") == "time_boxed"
                and s1.get("time_limit_seconds")
                else "已达时限提前收尾（time_boxed）"
                if s1.get("completion_reason") == "time_boxed"
                else f"单题查询均值 {_fmt_num(dur_sum['query_total']['mean'], digits=2)} 秒"
            ),
        ),
        (
            "缓存命中率",
            f"LLM {_fmt_pct(lc['hit_rate_percent'])}",
            f"Embedding {_fmt_pct(ec['item_hit_rate_percent'])}",
        ),
    ]
    cards_html = (
        '<div class="cards">'
        + "".join(
            f'<div class="card"><div class="label">{escape(label)}</div>'
            f'<div class="val">{_html_value(val)}</div>'
            f'<div class="sub">{escape(str(sub))}</div></div>'
            for label, val, sub in cards
        )
        + "</div>"
    )

    sec1 = _html_table(
        ["字段", "内容"],
        [
            ["测试对象", f"{s1['subject_name']}（{s1['subject_id']}）"],
            [
                "对象类型",
                "Agent Memory（自研）"
                if s1["subject_type"] == "agent_memory"
                else "竞品",
            ],
            *_mcp_report_rows(s1),
            ["代码仓库", s1["repository"] or "—"],
            *(
                [["代码分支 / 引用", str(s1["ref"])]]
                if s1.get("ref")
                else []
            ),
            [
                "被测代码版本 / 评测工具版本",
                f"{s1['commit'] or '—'} / {s1['kit_commit'] or '—'}",
            ],
            ["任务编号 / 评测日期", f"{s1['run_id']}（{s1['run_date']}）"],
            [
                "开始 / 结束时间",
                f"{s1['started_at'] or '—'} / {s1['finished_at'] or '—'}",
            ],
            [
                "评测样本集",
                f"{sel['selection_key'] or '—'} · 共 {sel['dataset_count']} 个数据集 · {sel['history_count']} 份历史（{_fmt_num(sel['event_count'])} 条事件）· {sel['question_count']} 道题",
            ],
        ],
        table_class="kv-table",
    )
    sec2 = _html_table(
        ["配置项", "配置值"],
        [
            ["配置组", _ConfigGroupLink(_config_name(s2), f" — {s2['description'] or '—'}")],
            [
                "检索深度档位",
                ", ".join(f"Top {k}" for k in s2["cutoffs"])
                + f"（主评 Top {s2['primary_cutoff']}）",
            ],
            [
                "LLM 模型 / 推理参数",
                f"{llm_cfg.get('model', '—')} @ {llm_cfg.get('endpoint', '—')} · 最大输出 Token：{_fmt_num(llm_cfg.get('max_tokens'))} · 深度思考：{_fmt_toggle(llm_cfg.get('thinking_enabled'))}",
            ],
            [
                "Embedding 模型 / 维度",
                f"{emb_cfg.get('model', '—')}（{_fmt_num(emb_cfg.get('dimensions'))} 维，模型版本：{_fmt_embed_digest(emb_cfg.get('digest'))}）",
            ],
            ["系统参数", _fmt_system_params(s2.get("system_params"))],
            [
                "缓存策略",
                f"LLM：{_fmt_cache_mode(cache_cfg.get('llm_cache_mode'))} · Embedding：{_fmt_cache_mode(cache_cfg.get('embedding_cache_mode'))}",
            ],
            ["方法指纹", s2["method_fingerprint"] or "—"],
        ],
        table_class="kv-table",
    )
    sec3_overview = _html_table(
        ["总览指标", "数值"],
        [
            [
                "计划题数 / 成功题数 / 失败 / 阻塞",
                f"{acc['planned_questions']} / {acc['succeeded_questions']} / {acc['failed_questions']} / {acc['blocked_questions']}",
            ],
            [
                "总正确率（综合均分 / 已评题）",
                f"{_fmt_pct(acc['overall_mean_score_percent'])}（{_fmt_num(acc['overall_mean_score'], digits=4)}）",
            ],
            [
                "总正确率（综合均分 / 全部计划题）",
                f"{_fmt_pct(acc['overall_mean_score_planned_percent'])}（{_fmt_num(acc['overall_mean_score_planned'], digits=4)}）",
            ],
            [
                "对错题正确率（答对 / 对错题总数）",
                f"{acc['binary_correct']} / {acc['binary_total']}（{_fmt_pct(acc['binary_accuracy_percent'])}）",
            ],
            [
                "按点打分题均分（如 BEAM）",
                f"{_fmt_num(acc['continuous_mean_score'], digits=4)}（{acc['continuous_count']} 题）",
            ],
        ],
        table_class="kv-table",
    )
    sec3_cutoff_html = ""
    if len(acc.get("by_cutoff") or []) > 1:
        sec3_cutoff_html = "<h3>按检索深度汇总</h3>" + _html_table(
            [
                "检索深度",
                "完成 / 计划",
                "综合均分（总正确率）",
                "对错题正确率",
                "按点打分均分",
            ],
            [
                [
                    f"Top {row['top_k']}",
                    f"{row['succeeded_questions']}/{row['planned_questions']}",
                    _fmt_pct(row["overall_mean_score_percent"]),
                    f"{row['binary_correct']}/{row['binary_total']}（{_fmt_pct(row['binary_accuracy_percent'])}）",
                    _fmt_num(row["continuous_mean_score"], digits=4),
                ]
                for row in acc["by_cutoff"]
            ],
            col_classes=["col-nowrap", "num", "num", "num", "num"],
        )
    sec3_ds = _html_table(
        ["数据集", "评分指标", "完成 / 计划", "对错题通过", "均分"],
        [
            [
                row["dataset_name"],
                _fmt_metric_name(row["metric_name"]),
                f"{row['succeeded_questions']}/{row['planned_questions']}",
                f"{row['binary_correct']}/{row['binary_total']}"
                if row["binary_total"]
                else "—",
                _fmt_num(row["mean_score"], digits=4),
            ]
            for row in acc["by_dataset"]
        ],
        col_classes=["col-nowrap", "col-nowrap", "num", "num", "num"],
    )
    diag_sum = s3.get("failure_diagnosis_summary") or {}
    sec3_diag_sum_html = ""
    if diag_sum.get("failed_or_imperfect_count") or diag_sum.get(
        "gold_annotated_count"
    ):
        recall_note = (
            f"金标证据 Top {escape(str(s3['primary_cutoff']))} 召回率：<strong>{escape(_fmt_pct(diag_sum.get('evidence_recall_at_k_percent')))}</strong>"
            f"（完全命中 {escape(str(diag_sum.get('gold_full_hit_count', 0)))}/{escape(str(diag_sum.get('gold_annotated_count', 0)))} 题）"
            if diag_sum.get("gold_annotated_count")
            else "当前样本集无金标证据标注"
        )
        diag_bar_html = ""
        diag_table = ""
        if diag_sum.get("by_category"):
            tone_color_map = {
                "fail": "#ef4444",
                "warn": "#f59e0b",
                "neutral": "#64748b",
                "pass": "#10b981",
            }
            cat_palette = ["#ef4444", "#f97316", "#f59e0b", "#8b5cf6", "#3b82f6", "#06b6d4", "#64748b"]
            diag_bar_html = render_stacked_bar_html(
                [
                    {
                        "label": str(cat.get("label") or cat.get("code") or ""),
                        "value": int(cat.get("count") or 0),
                        "color": cat_palette[idx % len(cat_palette)]
                        if len(diag_sum["by_category"]) > 1
                        else tone_color_map.get(failure_tone(str(cat.get("code") or "")), "#ef4444"),
                    }
                    for idx, cat in enumerate(diag_sum["by_category"])
                ],
                title="错题根因占比分布",
                subtitle=f"共 {diag_sum.get('failed_or_imperfect_count', 0)} 道未满分/错题（点击下方表格行可按错因筛选）",
            )
            cat_trs = []
            for cat in diag_sum["by_category"]:
                qids_html = ", ".join(
                    f"<code>{escape(str(qid))}</code>" for qid in cat["query_ids"][:16]
                ) + (
                    f" 等共 {len(cat['query_ids'])} 题"
                    if len(cat["query_ids"]) > 16
                    else ""
                )
                cat_trs.append(
                    f'<tr class="diag-sum-row" data-jump-diag="{escape(str(cat["code"]))}" title="点击筛选该类错题">'
                    f'<td class="col-nowrap">{_diagnosis_badge_html(cat)}</td>'
                    f'<td class="num">{escape(str(cat["count"]))}</td>'
                    f'<td class="num">{escape(_fmt_pct(cat["share_percent"]))}</td>'
                    f"<td>{qids_html}</td>"
                    f"</tr>"
                )
            diag_table = (
                "<div class='scroll'><table><thead><tr>"
                '<th class="col-nowrap">错因类别（点击筛选）</th><th class="num">题数</th><th class="num">占错题比例</th><th>涉及题目 ID</th>'
                f"</tr></thead><tbody>{''.join(cat_trs)}</tbody></table></div>"
            )
        sec3_diag_sum_html = (
            f"<h3>错题根因分布</h3>"
            f"<p class='note'>主评 Top {escape(str(s3['primary_cutoff']))} 共 {escape(str(diag_sum.get('failed_or_imperfect_count', 0)))} 道未满分/错题 · {recall_note}</p>"
            + diag_bar_html
            + diag_table
        )

    all_q_rows = s3["questions"]
    primary_cutoff_int = int(s3.get("primary_cutoff") or 0)
    cutoffs_list = [int(c) for c in (s2.get("cutoffs") or s3.get("cutoffs") or ()) if str(c).isdigit()]
    multi_cutoff = len(cutoffs_list) > 1
    primary_q_rows = (
        [r for r in all_q_rows if int(r.get("top_k", 0)) == primary_cutoff_int]
        if multi_cutoff
        else all_q_rows
    ) or all_q_rows
    tok_by_key_html: dict[tuple[str, str, int], Mapping[str, Any]] = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s4.get("questions") or ())
        if isinstance(r, Mapping)
    }
    dur_by_key_html: dict[tuple[str, str, int], Mapping[str, Any]] = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s5.get("questions") or ())
        if isinstance(r, Mapping)
    }
    lp_for_p95 = s5.get("latency_profile") if isinstance(s5.get("latency_profile"), Mapping) else {}
    # Match threshold scale 1-to-1 with row display (_row_ret_ms = raw retrieval_ms, including admission wait)
    # so high-throttling runs never mark 100% of rows as slow against a net_ms threshold.
    slow_ret_threshold_ms = ((lp_for_p95.get("retrieval") or {}).get("all_ms") or {}).get("p95")
    if not is_finite_number(slow_ret_threshold_ms):
        ret_ms_fallback = [
            rm
            for dr in dur_by_key_html.values()
            if (rm := _row_ret_ms(dr)) is not None
        ]
        slow_ret_threshold_ms = (
            compute_distribution(ret_ms_fallback, digits=1).get("p95")
            if ret_ms_fallback
            else None
        )

    failed_count_all = sum(
        1
        for r in primary_q_rows
        if isinstance(r.get("diagnosis"), Mapping)
        and r["diagnosis"].get("code") not in {"", "passed"}
    )
    slow_count_all = 0
    if is_finite_number(slow_ret_threshold_ms) and float(slow_ret_threshold_ms) > 0.0:
        for r in primary_q_rows:
            dr = dur_by_key_html.get((str(r["source_id"]), str(r["query_id"]), int(r["top_k"])), {})
            rm = _row_ret_ms(dr)
            if rm is not None and rm >= float(slow_ret_threshold_ms):
                slow_count_all += 1

    diag_counts_all: Counter[str] = Counter()
    diag_labels_all: dict[str, str] = {}
    ds_labels_all: dict[str, str] = {}
    for r in primary_q_rows:
        ds_labels_all[str(r["source_id"])] = str(r["dataset_name"])
        d = r.get("diagnosis") if isinstance(r.get("diagnosis"), Mapping) else {}
        c = str(d.get("code") or "")
        if c and c != "passed":
            diag_counts_all[c] += 1
            diag_labels_all[c] = str(d.get("label") or c)

    filter_chips = [
        f'<button type="button" class="chip active" data-filter-mode="all">{"主 Top " + str(primary_cutoff_int) + " " if multi_cutoff else ""}全部 ({len(primary_q_rows)})</button>',
    ]
    if failed_count_all:
        filter_chips.append(
            f'<button type="button" class="chip" data-filter-mode="failed">仅看错题 ({failed_count_all})</button>'
        )
    if slow_count_all and is_finite_number(slow_ret_threshold_ms):
        filter_chips.append(
            f'<button type="button" class="chip" data-filter-mode="slow">仅看慢检索 &ge;{escape(_fmt_num(slow_ret_threshold_ms, digits=0))}ms ({slow_count_all})</button>'
        )
    for code, cnt in diag_counts_all.most_common():
        filter_chips.append(
            f'<button type="button" class="chip" data-filter-diag="{escape(code)}">{escape(diag_labels_all[code])} ({cnt})</button>'
        )
    topk_select_html = ""
    if multi_cutoff:
        topk_opts = "".join(
            f'<option value="{c}"{" selected" if c == primary_cutoff_int else ""}>Top {c}{"（主评）" if c == primary_cutoff_int else ""}</option>'
            for c in sorted(set(cutoffs_list))
        ) + '<option value="">全部 Top K</option>'
        topk_select_html = f'<select id="q-topk-filter" class="filter-select" aria-label="按 Top K 筛选">{topk_opts}</select>'
    ds_select_html = ""
    if len(ds_labels_all) > 1:
        opts = '<option value="">全部数据集</option>' + "".join(
            f'<option value="{escape(sid)}">{escape(dname)}</option>'
            for sid, dname in sorted(ds_labels_all.items())
        )
        ds_select_html = f'<select id="q-ds-filter" class="filter-select" aria-label="按数据集筛选">{opts}</select>'
    view_tabs_html = (
        '<div class="view-tabs" id="q-view-tabs" role="group" aria-label="表格列视图切换">'
        '<button type="button" class="view-tab active" data-view-set="overview" aria-pressed="true">总览</button>'
        '<button type="button" class="view-tab" data-view-set="latency" aria-pressed="false">详细耗时</button>'
        '<button type="button" class="view-tab" data-view-set="token" aria-pressed="false">详细 Token</button>'
        '<button type="button" class="view-tab" data-view-set="all" aria-pressed="false">全部列</button>'
        "</div>"
    )
    sort_select_html = (
        '<select id="q-sort" class="filter-select" aria-label="排序方式">'
        '<option value="default">排序：默认顺序</option>'
        '<option value="ret_desc">排序：检索最慢 ↓</option>'
        '<option value="local_ret_desc">排序：本地引擎最慢 ↓</option>'
        '<option value="e2e_desc">排序：用户 E2E 最慢 ↓</option>'
        '<option value="tok_logical_desc">排序：查询含缓存等效 Token 最多 ↓</option>'
        '<option value="tok_desc">排序：查询实际 Token 最多 ↓</option>'
        '<option value="alloc_tok_logical_desc">排序：均摊含缓存等效 Token 最多 ↓</option>'
        '<option value="alloc_tok_desc">排序：均摊实际 Token 最多 ↓</option>'
        '<option value="score_asc">排序：得分最低 ↑</option>'
        "</select>"
    )
    expand_btns = (
        '<span class="toolbar-actions">'
        + (
            '<button type="button" class="chip ghost" data-bulk="expand">展开当前页错题</button>'
            if failed_count_all
            else ""
        )
        + '<button type="button" class="chip ghost" data-bulk="collapse">全部收起</button>'
        + '<button type="button" class="chip ghost" id="q-export-csv" title="导出当前筛选结果的全量耗时与 Token 字段 CSV">导出 CSV</button>'
        + '<button type="button" class="chip ghost" id="q-reeval-targeted" hidden title="带着当前筛选出的题目 ID 跳转控制台发起定向复测">用当前筛选题发起定向复测 →</button>'
        + "</span>"
    )
    search_html = '<input id="q-search" class="filter-input" type="search" placeholder="搜索题目 ID 或题干…" aria-label="搜索题目">'
    sec3_toolbar_html = (
        f'<div class="q-toolbar" id="q-toolbar">'
        f"{view_tabs_html}"
        f'<div class="chip-group">{"".join(filter_chips)}</div>'
        f"{topk_select_html}{ds_select_html}{sort_select_html}{search_html}{expand_btns}"
        f"</div>"
        f'<p class="note">提示：可切换「总览 / 详细耗时 / 详细 Token / 全部列」通览全部题目的分阶段耗时与含缓存等效 Token；点击任意行可就地展开题干、标准答案与召回证据；支持导出当前筛选结果为 CSV。</p>'
    )

    has_any_error = any(bool(r.get("error")) for r in all_q_rows)
    # Column visibility classes:
    # - anchor columns (no v-col): always visible in all 4 views
    # - v-col + v-ov / v-lat / v-tok: visible in matching preset view(s) and in "all"
    q_headers_spec: list[tuple[str, str]] = [
        ("#", "num col-sticky-idx"),
        ("题目 ID", "col-sticky"),
        ("数据集", "col-nowrap"),
        ("题型", "col-nowrap v-col v-ov"),
        ("Top K", "num"),
        ("状态", "col-nowrap v-col v-ov"),
        ("得分", "num v-col v-ov"),
        ("结果", "col-nowrap"),
        ("检索耗时\n（ms）", "num v-col v-ov v-lat"),
        ("本地引擎\n（ms）", "num v-col v-lat"),
        ("检索冷暖", "col-nowrap v-col v-lat"),
        ("答案生成\n（秒）", "num v-col v-lat"),
        ("用户 E2E\n（秒）", "num v-col v-ov v-lat"),
        ("自动判分\n（秒）", "num v-col v-lat"),
        ("单题评测总计\n（秒）", "num v-col v-lat"),
        ("记忆构建\n（均摊，秒）", "num v-col v-lat"),
        ("同历史\n题数", "num v-col v-tok"),
        ("记忆构建均摊\n（实际 / 等效）", "num v-col v-tok"),
        ("记忆检索\n（实际 / 等效）", "num v-col v-tok"),
        ("答案生成\n（实际 / 等效）", "num v-col v-tok"),
        ("自动判分\n（实际 / 等效）", "num v-col v-tok"),
        ("单题查询 Token\n（实际 / 等效）", "num v-col v-ov v-tok"),
        ("单题均摊总 Token\n（实际 / 等效）", "num v-col v-ov v-tok"),
        ("均摊\nEmbedding", "num v-col v-tok"),
        ("召回\n条数", "num v-col v-ov"),
        ("证据\n命中", "col-nowrap v-col v-ov"),
        ("错因 / 详情", "col-nowrap"),
    ]
    if has_any_error:
        q_headers_spec.append(("错误", "col-err v-col v-ov"))
    q_thead = "".join(
        f"<th{f' class={chr(34)}{cls}{chr(34)}' if cls else ''}>"
        + "<br>".join(escape(p) for p in h.split("\n"))
        + "</th>"
        for h, cls in q_headers_spec
    )
    q_tbody_parts: list[str] = []
    for orig_pos, row in enumerate(all_q_rows):
        qkey = (str(row["source_id"]), str(row["query_id"]), int(row["top_k"]))
        tok_row = tok_by_key_html.get(qkey)
        dur_row = dur_by_key_html.get(qkey)
        dur_stages = (
            dur_row.get("stages_seconds")
            if (isinstance(dur_row, Mapping) and isinstance(dur_row.get("stages_seconds"), Mapping))
            else {}
        )
        tok_stages = (
            tok_row.get("stages")
            if (isinstance(tok_row, Mapping) and isinstance(tok_row.get("stages"), Mapping))
            else {}
        )
        ret_ms_val = _row_ret_ms(dur_row) if dur_row else None
        ret_loc_ms = (
            float(dur_row["retrieval_local_ms"])
            if (dur_row and is_finite_number(dur_row.get("retrieval_local_ms")))
            else None
        )
        e2e_s_val = _row_user_e2e_s(dur_row) if dur_row else None
        q_tok_val = _tok_actual_val(tok_row, "query_llm_total_tokens")
        q_tok_logical_val = _tok_logical_val(
            tok_row, "query_llm_logical_total_tokens", "query_llm_total_tokens"
        )
        alloc_tok_val = _tok_actual_val(tok_row, "allocated_llm_total_tokens")
        alloc_tok_logical_val = _tok_logical_val(
            tok_row,
            "allocated_llm_logical_total_tokens",
            "allocated_llm_total_tokens",
        )
        score_sort_val = (
            float(row["score"]) if is_finite_number(row.get("score")) else -999.0
        )
        is_slow_row = (
            is_finite_number(slow_ret_threshold_ms)
            and float(slow_ret_threshold_ms) > 0.0
            and ret_ms_val is not None
            and ret_ms_val >= float(slow_ret_threshold_ms)
        )
        diag = row.get("diagnosis") if isinstance(row.get("diagnosis"), Mapping) else {}
        diag_code = str(diag.get("code") or "")
        is_failed_row = bool(diag_code and diag_code != "passed")
        row_id = f"diag-row-{orig_pos + 1}"
        q_search_blob = f"{row['query_id']} {row.get('question', '')}".lower()
        metric_tip = _fmt_metric_name(row["metric_name"])
        if is_failed_row:
            tone = failure_tone(diag_code)
            diag_label_txt = str(diag.get("label") or diag_code)
            diag_cell = (
                f'<button type="button" class="diag-toggle badge {tone}" '
                f'data-target="{row_id}" aria-expanded="false">'
                f'{escape(diag_label_txt)} <span class="caret">▾</span></button>'
            )
            tr_cls = "q-row q-failed"
        else:
            diag_label_txt = str(diag.get("label") or "通过")
            diag_cell = (
                f'<button type="button" class="diag-toggle badge pass" '
                f'data-target="{row_id}" aria-expanded="false">'
                f'{escape(diag_label_txt)} <span class="caret">▾</span></button>'
            )
            tr_cls = "q-row"
        tr_attrs = (
            f' class="{tr_cls}" data-orig-idx="{orig_pos}" '
            f'data-qid="{escape(str(row["query_id"]))}" '
            f'data-topk="{escape(str(row["top_k"]))}" '
            f'data-diag="{escape(diag_code or "passed")}" '
            f'data-ds="{escape(str(row["source_id"]))}" '
            f'data-search="{escape(q_search_blob)}" '
            f'data-failed="{"1" if is_failed_row else "0"}" '
            f'data-slow="{"1" if is_slow_row else "0"}" '
            f'data-ret-ms="{ret_ms_val if ret_ms_val is not None else -1:.2f}" '
            f'data-local-ret-ms="{ret_loc_ms if ret_loc_ms is not None else -1:.2f}" '
            f'data-e2e-s="{e2e_s_val if e2e_s_val is not None else -1:.4f}" '
            f'data-q-tok="{q_tok_val:.2f}" '
            f'data-q-tok-logical="{q_tok_logical_val:.2f}" '
            f'data-alloc-tok="{alloc_tok_val:.2f}" '
            f'data-alloc-tok-logical="{alloc_tok_logical_val:.2f}" '
            f'data-score="{score_sort_val:.6f}" '
            f'data-target="{row_id}"'
        )
        ret_tag = _fmt_ret_cache_tag((dur_row or {}).get("retrieval_cache_state"))
        ret_cache_lbl = _fmt_ret_cache_label((dur_row or {}).get("retrieval_cache_state")) if dur_row else "—"
        ret_meta_parts: list[str] = []
        if ret_tag:
            ret_meta_parts.append(ret_tag)
        if ret_loc_ms is not None:
            ret_meta_parts.append(f"本地 {_fmt_num(ret_loc_ms, digits=1)}ms")
        ret_meta_html = (
            f' <span class="muted only-ov">（{escape(" · ".join(ret_meta_parts))}）</span>'
            if ret_meta_parts
            else ""
        )
        ret_plain_txt = _fmt_num(ret_ms_val, digits=1) if ret_ms_val is not None else "—"
        ret_cell_txt = f"{ret_plain_txt}{ret_meta_html}" if ret_ms_val is not None else "—"
        q_tok_cell_txt = (
            _fmt_actual_logical(q_tok_val, q_tok_logical_val)
            if tok_row is not None
            else "—"
        )
        alloc_tok_cell_txt = (
            _fmt_actual_logical(alloc_tok_val, alloc_tok_logical_val)
            if tok_row is not None
            else "—"
        )
        h_alloc_cell = (
            _fmt_actual_logical(
                _tok_actual_val(tok_stages.get("history_build_allocated")),
                _tok_logical_val(tok_stages.get("history_build_allocated")),
            )
            if tok_row is not None
            else "—"
        )
        r_tok_cell = (
            _fmt_actual_logical(
                _tok_actual_val(tok_stages.get("retrieval")),
                _tok_logical_val(tok_stages.get("retrieval")),
            )
            if tok_row is not None
            else "—"
        )
        a_tok_cell = (
            _fmt_actual_logical(
                _tok_actual_val(tok_stages.get("answer")),
                _tok_logical_val(tok_stages.get("answer")),
            )
            if tok_row is not None
            else "—"
        )
        j_tok_cell = (
            _fmt_actual_logical(
                _tok_actual_val(tok_stages.get("judge")),
                _tok_logical_val(tok_stages.get("judge")),
            )
            if tok_row is not None
            else "—"
        )
        err_raw = str(row["error"] or "").strip()
        err_td = (
            f'<td class="col-err v-col v-ov"><span class="err-clip" title="{escape(err_raw)}">{escape(err_raw or "—")}</span></td>'
            if has_any_error
            else ""
        )
        q_tbody_parts.append(
            f"<tr{tr_attrs}>"
            f'<td class="num col-sticky-idx">{escape(str(row["index"]))}</td>'
            f'<td class="col-sticky"><code>{escape(str(row["query_id"]))}</code></td>'
            f'<td class="col-nowrap">{escape(str(row["dataset_name"]))}</td>'
            f'<td class="col-nowrap v-col v-ov">{escape(_fmt_task_family(row["canonical_family"] or row["raw_family"]))}</td>'
            f'<td class="num">{escape(str(row["top_k"]))}</td>'
            f'<td class="col-nowrap v-col v-ov">{_status_badge_html(row["status"])}</td>'
            f'<td class="num v-col v-ov" title="评分指标：{escape(metric_tip)}">{escape(_fmt_num(row["score"], digits=4))}</td>'
            f'<td class="col-nowrap">{_result_badge_html(row["result_label"], score=row.get("score"), status=row.get("status"))}</td>'
            f'<td class="num col-nowrap v-col v-ov v-lat" data-csv="{escape(ret_plain_txt)}">{ret_cell_txt}</td>'
            f'<td class="num v-col v-lat">{escape(_fmt_num(ret_loc_ms, digits=1))}</td>'
            f'<td class="col-nowrap v-col v-lat">{escape(ret_cache_lbl)}</td>'
            f'<td class="num v-col v-lat">{escape(_fmt_num(dur_stages.get("answer"), digits=2))}</td>'
            f'<td class="num v-col v-ov v-lat">{escape(_fmt_num(e2e_s_val, digits=2))}</td>'
            f'<td class="num v-col v-lat">{escape(_fmt_num(dur_stages.get("judge"), digits=2))}</td>'
            f'<td class="num v-col v-lat">{escape(_fmt_num((dur_row or {}).get("query_total_seconds") if (dur_row or {}).get("query_total_seconds") is not None else dur_stages.get("query_total"), digits=2))}</td>'
            f'<td class="num v-col v-lat">{escape(_fmt_num(dur_stages.get("history_build_allocated"), digits=2))}</td>'
            f'<td class="num v-col v-tok">{escape(_fmt_num((tok_row or {}).get("history_shared_by")))}</td>'
            f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">{escape(h_alloc_cell)}</td>'
            f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">{escape(r_tok_cell)}</td>'
            f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">{escape(a_tok_cell)}</td>'
            f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">{escape(j_tok_cell)}</td>'
            f'<td class="num col-nowrap v-col v-ov v-tok" title="实际消耗 / 含缓存等效">{escape(q_tok_cell_txt)}</td>'
            f'<td class="num col-nowrap v-col v-ov v-tok" title="实际消耗 / 含缓存等效">{escape(alloc_tok_cell_txt)}</td>'
            f'<td class="num v-col v-tok">{escape(_fmt_num((tok_row or {}).get("allocated_embedding_tokens")))}</td>'
            f'<td class="num v-col v-ov">{escape(_fmt_num(row["actual_k"]))}</td>'
            f'<td class="col-nowrap v-col v-ov">{escape(_fmt_evidence_hit(row.get("evidence_check")))}</td>'
            f'<td class="col-nowrap" data-csv="{escape(diag_label_txt)}">{diag_cell}</td>'
            f"{err_td}"
            f"</tr>"
            f'<tr id="{row_id}" class="diag-row" hidden>'
            f'<td colspan="{len(q_headers_spec)}">{_render_question_detail_body_html(row, tok_row=tok_row, dur_row=dur_row)}</td>'
            f"</tr>"
        )
    pager_html = (
        '<div class="q-pager" id="q-pager">'
        '<span id="q-pager-info"></span>'
        '<div class="q-pager-controls">'
        '<label for="q-page-size">每页</label>'
        '<select id="q-page-size" class="filter-select" aria-label="每页显示条数">'
        '<option value="25" selected>25 条</option>'
        '<option value="50">50 条</option>'
        '<option value="100">100 条</option>'
        '<option value="0">全部</option>'
        "</select>"
        '<button type="button" class="chip" id="q-prev-page">上一页</button>'
        '<button type="button" class="chip" id="q-next-page">下一页</button>'
        "</div></div>"
    )
    safe_run_slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s1.get("run_id") or "report")).strip("_") or "report"
    subject_type_slug = str(s1.get("subject_type") or s1.get("subject_id") or "agent_memory")
    sec3_q = (
        f'{sec3_toolbar_html}<div class="scroll"><table id="q-detail-table" class="wide-table" data-view="overview" data-run-id="{escape(safe_run_slug)}" data-subject-type="{escape(subject_type_slug)}">'
        f"<thead><tr>{q_thead}</tr></thead>"
        f"<tbody>{''.join(q_tbody_parts)}</tbody>"
        f"</table></div>{pager_html}"
    )
    sec3_diag_details_html = ""
    sec4_sum = _html_table(
        [
            "阶段",
            "实际调用\n次数",
            "输入 Token",
            "输出 Token",
            "LLM 实际\n消耗 Token",
            "LLM 含缓存\n等效 Token",
            "Embedding\nToken",
        ],
        [
            [
                label,
                _fmt_num(tot[k]["upstream_requests"]),
                _fmt_num(tot[k]["prompt_tokens"]),
                _fmt_num(tot[k]["completion_tokens"]),
                _fmt_num(tot[k]["total_tokens"]),
                _fmt_num(tot[k]["logical_total_tokens"]),
                _fmt_num(tot[k]["embedding_tokens"]),
            ]
            for k, label in (
                ("history_build", "记忆构建"),
                ("retrieval", "记忆检索"),
                ("answer", "答案生成"),
                ("judge", "自动判分"),
            )
        ]
        + [
            [
                "合计",
                f"{_fmt_num(tot['all_llm']['upstream_requests'])} + {_fmt_num(tot['all_embedding']['upstream_requests'])}",
                _fmt_num(tot["all_llm"]["prompt_tokens"]),
                _fmt_num(tot["all_llm"]["completion_tokens"]),
                _fmt_num(tot["all_llm"]["total_tokens"]),
                _fmt_num(tot["all_llm"]["logical_total_tokens"]),
                _fmt_num(tot["all_embedding"]["total_tokens"]),
            ]
        ],
        col_classes=["col-nowrap", "num", "num", "num", "num", "num", "num"],
    )
    tok_rows_pool = (
        [r for r in s4["questions"] if int(r.get("top_k", 0)) == primary_cutoff_int]
        if multi_cutoff
        else s4["questions"]
    ) or s4["questions"]
    top_tok_rows_html = sorted(
        tok_rows_pool,
        key=_top_token_sort_key,
        reverse=True,
    )[:10]
    sec4_top_trs = "".join(
        "<tr>"
        f'<td class="col-sticky"><button type="button" class="hotspot-qid" data-jump-view="token" data-jump-ds="{escape(str(r["source_id"]))}" data-jump-qid="{escape(str(r["query_id"]))}" data-jump-topk="{escape(str(r["top_k"]))}" title="跳转到统一明细表「详细 Token」视图查看该题"><code>{escape(str(r["query_id"]))}</code></button></td>'
        f'<td class="col-nowrap">{escape(str(r["dataset_name"]))}</td>'
        f'<td class="num">{escape(str(r["top_k"]))}</td>'
        f'<td class="num col-nowrap">{escape(_fmt_actual_logical(_tok_actual_val(r["stages"]["history_build_allocated"]), _tok_logical_val(r["stages"]["history_build_allocated"])))}</td>'
        f'<td class="num col-nowrap">{escape(_fmt_actual_logical(_tok_actual_val(r["stages"]["retrieval"]), _tok_logical_val(r["stages"]["retrieval"])))}</td>'
        f'<td class="num col-nowrap">{escape(_fmt_actual_logical(_tok_actual_val(r["stages"]["answer"]), _tok_logical_val(r["stages"]["answer"])))}</td>'
        f'<td class="num col-nowrap">{escape(_fmt_actual_logical(_tok_actual_val(r["stages"]["judge"]), _tok_logical_val(r["stages"]["judge"])))}</td>'
        f'<td class="num col-nowrap"><strong>{escape(_fmt_actual_logical(_tok_actual_val(r, "query_llm_total_tokens"), _tok_logical_val(r, "query_llm_logical_total_tokens", "query_llm_total_tokens")))}</strong></td>'
        f'<td class="num col-nowrap">{escape(_fmt_actual_logical(_tok_actual_val(r, "allocated_llm_total_tokens"), _tok_logical_val(r, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens")))}</td>'
        f'<td class="num">{escape(_fmt_num(r["allocated_embedding_tokens"]))}</td>'
        "</tr>"
        for r in top_tok_rows_html
    )
    sec4_q = (
        f'<h3>Top {len(top_tok_rows_html)} 最高 Token 消耗题目（按含缓存等效查询 Token 排序）'
        f'<button type="button" class="jump-btn" data-jump-view="token" data-jump-sort="tok_logical_desc">在统一明细表「详细 Token」视图查看全部 ({len(s4["questions"])} 题) →</button></h3>'
        '<div class="scroll"><table class="wide-table"><thead><tr>'
        '<th class="col-sticky">题目 ID（点击定位）</th><th class="col-nowrap">数据集</th><th class="num">Top K</th>'
        '<th class="num">记忆构建均摊<br>（实际 / 等效）</th><th class="num">记忆检索<br>（实际 / 等效）</th><th class="num">答案生成<br>（实际 / 等效）</th>'
        '<th class="num">自动判分<br>（实际 / 等效）</th><th class="num">单题查询 Token<br>（实际 / 等效）</th><th class="num">单题均摊总 Token<br>（实际 / 等效）</th>'
        '<th class="num">均摊<br>Embedding</th>'
        f"</tr></thead><tbody>{sec4_top_trs}</tbody></table></div>"
        if top_tok_rows_html
        else '<p class="note">暂无逐题 Token 记录。</p>'
    )
    sec5_sum = _html_table(
        [
            "阶段",
            "样本数",
            "累计（秒）",
            "均值（秒）",
            "P50（秒）",
            "P90（秒）",
            "P95（秒）",
            "P99（秒）",
            "最大（秒）",
        ],
        [
            [
                label,
                dur_sum[key]["count"],
                _fmt_num(dur_sum[key]["total"], digits=2),
                _fmt_num(dur_sum[key]["mean"], digits=2),
                _fmt_num(dur_sum[key]["p50"], digits=2),
                _fmt_num(dur_sum[key]["p90"], digits=2),
                _fmt_num(dur_sum[key].get("p95"), digits=2),
                _fmt_num(dur_sum[key].get("p99"), digits=2),
                _fmt_num(dur_sum[key]["max"], digits=2),
            ]
            for key, label in (
                ("history_build", "记忆构建（按历史）"),
                ("retrieval", "记忆检索"),
                ("answer", "答案生成"),
                ("user_e2e", "用户侧 E2E（不含判分）"),
                ("judge", "自动判分"),
                ("query_total", "单题评测总计"),
            )
            if key in dur_sum
        ],
        col_classes=["col-nowrap", *("num" for _ in range(8))],
    )
    lp_html_blocks: list[str] = []
    lp = s5.get("latency_profile") if isinstance(s5.get("latency_profile"), Mapping) else {}
    if lp:
        lw = lp.get("write") or {}
        lr = lp.get("retrieval") or {}
        le = lp.get("user_e2e") or {}
        lb = lp.get("benchmark_wall") or {}
        w_mode = lw.get("write_mode", "sync")
        w_gran = lw.get("write_granularity", "turn")
        w_mode_label = "异步抽取" if w_mode == "async" else "同步写入"
        w_gran_label = "按批均摊" if w_gran == "batch" else "逐条"
        rtot = lr.get("transport_totals_ms") or {}
        ret_bar = render_stacked_bar_html(
            [
                {
                    "label": "本地引擎（ES/Milvus/排序）",
                    "value": rtot.get("local_engine_ms") or 0.0,
                    "display": f"{_fmt_num((rtot.get('local_engine_ms') or 0.0) / 1000.0, digits=1)}s",
                    "color": "#0f766e",
                },
                {
                    "label": "上游模型/Embedding",
                    "value": rtot.get("upstream_http_ms") or 0.0,
                    "display": f"{_fmt_num((rtot.get('upstream_http_ms') or 0.0) / 1000.0, digits=1)}s",
                    "color": "#f59e0b",
                },
                {
                    "label": "限流排队等待",
                    "value": rtot.get("admission_wait_ms") or 0.0,
                    "display": f"{_fmt_num((rtot.get('admission_wait_ms') or 0.0) / 1000.0, digits=1)}s",
                    "color": "#ef4444",
                },
            ],
            title="检索阶段耗时构成（本地引擎 vs 上游模型 vs 限流排队）",
            subtitle=(
                f"冷请求 {lr.get('cold_count', 0)} · 暖缓存 {lr.get('warm_count', 0)}"
                f"（冷占比 {_fmt_pct(lr.get('cold_ratio_percent'))}）"
            ),
        )
        if ret_bar:
            lp_html_blocks.append(ret_bar)
        hist_scale_parts = [
            f"{b['label']} P95 {_fmt_num((b.get('local_engine_ms') or {}).get('p95'), digits=1)}ms"
            for b in (lr.get("by_history_length") or [])
        ]
        hist_scale_txt = " / ".join(hist_scale_parts) or "—"
        lp_rows = [
            [
                f"写入接口返回（{w_mode_label} · {w_gran_label}）",
                (lw.get("add_ack_ms") or {}).get("count", 0),
                f"{_fmt_num((lw.get('add_ack_ms') or {}).get('mean'), digits=1)} ms",
                f"{_fmt_num((lw.get('add_ack_ms') or {}).get('p50'), digits=1)} ms",
                f"{_fmt_num((lw.get('add_ack_ms') or {}).get('p95'), digits=1)} ms",
                f"{_fmt_num((lw.get('add_ack_ms') or {}).get('p99'), digits=1)} ms",
                f"首条 P50 {_fmt_num((lw.get('first_turn_ack_ms') or {}).get('p50'), digits=1)} ms · 稳态 P50 {_fmt_num((lw.get('steady_turn_ack_ms') or {}).get('p50'), digits=1)} ms",
            ],
            [
                "写入端到端就绪均摊（含后台排空）",
                lw.get("turns_count", 0),
                f"{_fmt_num(lw.get('weighted_effective_turn_ms'), digits=1)} ms",
                f"{_fmt_num((lw.get('effective_turn_ms') or {}).get('p50'), digits=1)} ms",
                f"{_fmt_num((lw.get('effective_turn_ms') or {}).get('p95'), digits=1)} ms",
                f"{_fmt_num((lw.get('effective_turn_ms') or {}).get('p99'), digits=1)} ms",
                (
                    f"吞吐 {_fmt_num(lw.get('overall_turns_per_second'), digits=2)} turns/s"
                    + (
                        f" · 后台排空 {_fmt_num((lw.get('async_drain_ms') or {}).get('total', 0) / 1000.0, digits=1)}s"
                        if w_mode == "async"
                        else ""
                    )
                ),
            ],
            [
                "检索耗时（去限流净值）",
                (lr.get("net_ms") or {}).get("count", 0),
                f"{_fmt_num((lr.get('net_ms') or {}).get('mean'), digits=1)} ms",
                f"{_fmt_num((lr.get('net_ms') or {}).get('p50'), digits=1)} ms",
                f"{_fmt_num((lr.get('net_ms') or {}).get('p95'), digits=1)} ms",
                f"{_fmt_num((lr.get('net_ms') or {}).get('p99'), digits=1)} ms",
                f"冷 P50/P95 {_fmt_num((lr.get('cold_ms') or {}).get('p50'), digits=1)}/{_fmt_num((lr.get('cold_ms') or {}).get('p95'), digits=1)} ms · 暖 P50/P95 {_fmt_num((lr.get('warm_ms') or {}).get('p50'), digits=1)}/{_fmt_num((lr.get('warm_ms') or {}).get('p95'), digits=1)} ms",
            ],
            [
                "检索本地引擎（ES/Milvus/排序）",
                (lr.get("local_engine_ms") or {}).get("count", 0),
                f"{_fmt_num((lr.get('local_engine_ms') or {}).get('mean'), digits=1)} ms",
                f"{_fmt_num((lr.get('local_engine_ms') or {}).get('p50'), digits=1)} ms",
                f"{_fmt_num((lr.get('local_engine_ms') or {}).get('p95'), digits=1)} ms",
                f"{_fmt_num((lr.get('local_engine_ms') or {}).get('p99'), digits=1)} ms",
                f"历史规模扩展：{hist_scale_txt}",
            ],
            [
                "用户侧 E2E（检索+作答，不含判分）",
                (le.get("net_seconds") or {}).get("count", 0),
                f"{_fmt_num((le.get('net_seconds') or {}).get('mean'), digits=2)} s",
                f"{_fmt_num((le.get('net_seconds') or {}).get('p50'), digits=2)} s",
                f"{_fmt_num((le.get('net_seconds') or {}).get('p95'), digits=2)} s",
                f"{_fmt_num((le.get('net_seconds') or {}).get('p99'), digits=2)} s",
                f"冷作答 P50/P95 {_fmt_num((le.get('cold_answer_seconds') or {}).get('p50'), digits=2)}/{_fmt_num((le.get('cold_answer_seconds') or {}).get('p95'), digits=2)} s · 答案缓存命中 {_fmt_pct(le.get('answer_cache_hit_rate_percent'))} · 吞吐 {_fmt_num(lb.get('effective_qpm'), digits=2)} 题/分",
            ],
        ]
        lp_html_blocks.append(
            "<h3>可比性能画像（写入 / 检索 / 用户侧 E2E）</h3>"
            + _html_table(
                ["性能维度", "样本数", "均值", "P50", "P95", "P99", "关键拆解"],
                lp_rows,
                col_classes=["col-nowrap", "num", "num", "num", "num", "num", ""],
            )
        )
    sec5_profile_html = "\n".join(lp_html_blocks)
    slow_rows_pool = (
        [r for r in s5["questions"] if int(r.get("top_k", 0)) == primary_cutoff_int]
        if multi_cutoff
        else s5["questions"]
    ) or s5["questions"]
    top_slow_rows_html = sorted(
        slow_rows_pool,
        key=lambda r: _row_ret_ms(r) if _row_ret_ms(r) is not None else -1.0,
        reverse=True,
    )[:10]
    sec5_top_trs = "".join(
        "<tr>"
        f'<td class="col-sticky"><button type="button" class="hotspot-qid" data-jump-view="latency" data-jump-ds="{escape(str(r["source_id"]))}" data-jump-qid="{escape(str(r["query_id"]))}" data-jump-topk="{escape(str(r["top_k"]))}" title="跳转到统一明细表「详细耗时」视图查看该题"><code>{escape(str(r["query_id"]))}</code></button></td>'
        f'<td class="col-nowrap">{escape(str(r["dataset_name"]))}</td>'
        f'<td class="num">{escape(str(r["top_k"]))}</td>'
        f'<td class="num"><strong>{escape(_fmt_num(_row_ret_ms(r), digits=1))}</strong></td>'
        f'<td class="num">{escape(_fmt_num(r.get("retrieval_local_ms"), digits=1))}</td>'
        f'<td class="col-nowrap">{escape(_fmt_ret_cache_label(r.get("retrieval_cache_state")))}</td>'
        f'<td class="num">{escape(_fmt_num(r["stages_seconds"]["answer"], digits=2))}</td>'
        f'<td class="num">{escape(_fmt_num(_row_user_e2e_s(r), digits=2))}</td>'
        f'<td class="num">{escape(_fmt_num(r["stages_seconds"]["judge"], digits=2))}</td>'
        f'<td class="num">{escape(_fmt_num(r["stages_seconds"]["history_build_allocated"], digits=2))}</td>'
        "</tr>"
        for r in top_slow_rows_html
    )
    sec5_q = (
        f'<h3>Top {len(top_slow_rows_html)} 最慢检索题目'
        f'<button type="button" class="jump-btn" data-jump-view="latency" data-jump-sort="ret_desc">在统一明细表「详细耗时」视图查看全部 ({len(s5["questions"])} 题) →</button></h3>'
        '<div class="scroll"><table class="wide-table"><thead><tr>'
        '<th class="col-sticky">题目 ID（点击定位）</th><th class="col-nowrap">数据集</th><th class="num">Top K</th>'
        '<th class="num">检索耗时<br>（ms）</th><th class="num">本地引擎<br>（ms）</th><th class="col-nowrap">检索冷暖</th>'
        '<th class="num">答案生成<br>（秒）</th><th class="num">用户 E2E<br>（秒）</th><th class="num">自动判分<br>（秒）</th>'
        '<th class="num">记忆构建<br>（均摊，秒）</th>'
        f"</tr></thead><tbody>{sec5_top_trs}</tbody></table></div>"
        if top_slow_rows_html
        else '<p class="note">暂无逐题耗时记录。</p>'
    )
    sec6_sum = _html_table(
        [
            "缓存类型",
            "缓存查询数",
            "命中数",
            "未命中数",
            "跳过缓存",
            "命中率",
            "实际调用次数",
            "节省量",
        ],
        [
            [
                "LLM 响应缓存（按请求）",
                _fmt_num(lc["lookups"]),
                _fmt_num(lc["hits"]),
                _fmt_num(lc["misses"]),
                _fmt_num(lc["bypass"]),
                _fmt_pct(lc["hit_rate_percent"]),
                _fmt_num(lc["upstream_requests"]),
                f"节省 {_fmt_num(lc['saved_requests'])} 次请求 / {_fmt_num(lc['saved_tokens'])} Token",
            ],
            [
                "Embedding 向量缓存（按文本条数）",
                _fmt_num(ec["item_lookups"]),
                _fmt_num(ec["item_hits"]),
                _fmt_num(ec["item_misses"]),
                _fmt_num(ec["item_bypass"]),
                _fmt_pct(ec["item_hit_rate_percent"]),
                f"{_fmt_num(ec['upstream_requests'])} 批 / {_fmt_num(ec['upstream_items'])} 条",
                f"节省 {_fmt_num(ec['saved_items'])} 条文本向量化",
            ],
            [
                "Embedding 向量缓存（按整批命中）",
                _fmt_num(ec["batch_lookups"]),
                _fmt_num(ec["fully_cached_batches"]),
                _fmt_num(ec["batch_lookups"] - ec["fully_cached_batches"]),
                "—",
                _fmt_pct(ec["batch_full_hit_rate_percent"]),
                _fmt_num(ec["upstream_requests"]),
                f"部分命中 {_fmt_num(ec['partially_cached_batches'])} 批",
            ],
        ],
        col_classes=[
            "col-nowrap",
            "num",
            "num",
            "num",
            "num",
            "num",
            "num",
            "col-nowrap",
        ],
    )
    sec6_stage = _html_table(
        [
            "阶段",
            "缓存查询数",
            "命中数",
            "未命中",
            "跳过缓存",
            "命中率",
            "实际调用次数",
            "节省 Token",
        ],
        [
            [
                _fmt_llm_stage(stage),
                _fmt_num(b["lookups"]),
                _fmt_num(b["hits"]),
                _fmt_num(b["misses"]),
                _fmt_num(b["bypass"]),
                _fmt_pct(b["hit_rate_percent"]),
                _fmt_num(b["upstream_requests"]),
                _fmt_num(b["saved_tokens"]),
            ]
            for stage, b in sorted(lc["by_stage"].items())
            if b["requests"] > 0
        ]
        or [["—", "0", "0", "0", "0", "—", "0", "0"]],
        col_classes=["col-nowrap", "num", "num", "num", "num", "num", "num", "num"],
    )
    sec6_phase = _html_table(
        [
            "执行阶段",
            "LLM 命中 / 查询",
            "LLM 命中率",
            "Embedding 命中 / 查询（条）",
            "Embedding 命中率",
        ],
        [
            [
                phase_label,
                f"{_fmt_num(lc['by_phase'][phase]['hits'])} / {_fmt_num(lc['by_phase'][phase]['lookups'])}",
                _fmt_pct(lc["by_phase"][phase]["hit_rate_percent"]),
                f"{_fmt_num(ec['by_phase'][phase]['item_hits'])} / {_fmt_num(ec['by_phase'][phase]['item_lookups'])}",
                _fmt_pct(ec["by_phase"][phase]["item_hit_rate_percent"]),
            ]
            for phase, phase_label in (
                ("history_build", "记忆构建阶段"),
                ("query_eval", "题目评测阶段"),
            )
        ],
        col_classes=["col-nowrap", "num", "num", "num", "num"],
    )

    top_badges: list[tuple[str, str]] = [
        (f"Top {s3['primary_cutoff']}", "info"),
    ]
    if code_source_badge:
        top_badges.append((code_source_badge, "neutral"))
    if s1.get("commit"):
        top_badges.append((str(s1["commit"])[:8], "neutral"))
    if s1.get("completion_reason") == "time_boxed":
        top_badges.append(("8h 兜底截断", "warn"))
    parents = [("报告总目录", "../../"), ("跨天趋势看板", "../../daily-trend.html"), ("当日汇总", "../daily-summary.html")]
    if s2["config_group"] == "console" or s2.get("description") == "本地任务控制台":
        parents = [("任务管理", "/#/tasks")]
    topbar_html = render_topbar_html(
        breadcrumbs=[*parents, (f"{s1['subject_name']} ({s2['config_group']})", None)],
        badges=top_badges,
    )
    meta_parts = []
    if code_source_meta:
        meta_parts.append(f"代码来源：{code_source_meta}")
    meta_parts.extend(
        [
            f"样本集：{sel['selection_key'] or '—'}",
            f"共 {sel['dataset_count']} 个数据集 / {sel['question_count']} 题",
            f"整轮耗时 {_fmt_num(s1['total_wall_seconds'], digits=2)} 秒",
            f"生成时间 {report['generated_at']}",
        ]
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日评测报告 · {escape(s1["subject_name"])}（{escape(s2["config_group"])}）· {escape(s1["run_date"])}</title>
{THEME_INIT_SCRIPT}
<style>
{REPORT_THEME_CSS}
</style>
{DAILY_QUESTION_LAYOUT}
</head>
<body>
{topbar_html}
<main>
<header class="page-head">
  <div class="eyebrow">每日评测报告 · {escape(s1["run_date"])}</div>
  <h1>{escape(s1["subject_name"])}（{escape(s2["config_group"])}）</h1>
  <p class="meta">{escape(" · ".join(meta_parts))}</p>
  <nav>
    <a href="#s1">1. 测试对象</a>
    <a href="#s2">2. 配置组</a>
    <a href="#s3">3. 题目结果与总正确率</a>
    <a href="#s4">4. 分阶段 Token</a>
    <a href="#s5">5. 分阶段耗时</a>
    <a href="#s6">6. 缓存命中率</a>
  </nav>
</header>
{cards_html}
<section id="s1"><h2>1. 测试对象</h2>{sec1}</section>
<section id="s2"><h2>2. 配置组</h2>{sec2}</section>
<section id="s3"><h2>3. 每道题的结果与总正确率（主评 Top {s3["primary_cutoff"]}）</h2>
  <h3>总览指标</h3>{sec3_overview}
  {sec3_cutoff_html}
  <h3>按数据集评分汇总</h3>{sec3_ds}
  {sec3_diag_sum_html}
  <h3>每道题统一明细（结果 + 耗时 + Token）</h3>{sec3_q}
  {sec3_diag_details_html}
</section>
<section id="s4"><h2>4. 每道题的 Token 消耗（分阶段）</h2>
  <p class="note">{escape(s4["accounting_note"])}</p>
  <h3>分阶段 Token 汇总</h3>{sec4_sum}
  {sec4_q}
</section>
<section id="s5"><h2>5. 每道题的执行时间（分阶段）</h2>
  <p class="note">{escape(s5["accounting_note"])}</p>
  {sec5_profile_html}
  <h3>分阶段耗时统计（秒）</h3>{sec5_sum}
  {sec5_q}
</section>
<section id="s6"><h2>6. LLM 缓存与 Embedding 缓存命中率统计</h2>
  {sec6_sum}
  <h3>LLM 缓存分阶段统计</h3>{sec6_stage}
  <h3>按执行阶段统计（LLM + Embedding）</h3>{sec6_phase}
</section>
<footer>
  评测日期：{escape(s1["run_date"])} · 生成时间：{escape(report["generated_at"])} · 校验码：{escape(report["report_content_sha256"][:12])} ·
  <a href="daily_eval_report.json">数据文件 (JSON)</a> · <a href="daily_eval_report.md">Markdown 版本</a>
</footer>
</main>
{THEME_TOGGLE_SCRIPT}
<script>
(function(){{
  var table = document.getElementById('q-detail-table');
  if (!table) return;
  var tbody = table.querySelector('tbody');
  var topkEl = document.getElementById('q-topk-filter');
  var state = {{view: 'overview', mode: 'all', diag: '', ds: '', topk: topkEl ? topkEl.value : '', q: '', sort: 'default', page: 1, pageSize: 25}};
  if (topkEl) {{
    topkEl.addEventListener('change', function() {{
      state.topk = topkEl.value || '';
      state.page = 1;
      applyFilters();
    }});
  }}
  var lastMatched = [];
  var pairs = [];
  tbody.querySelectorAll('tr.q-row').forEach(function(row) {{
    var tid = row.getAttribute('data-target');
    pairs.push({{row: row, detail: tid ? document.getElementById(tid) : null}});
  }});
  function numAttr(el, attr) {{
    var v = parseFloat(el.getAttribute(attr));
    return isNaN(v) ? -1 : v;
  }}
  function setView(v) {{
    if (!v) return;
    state.view = v;
    table.setAttribute('data-view', v);
    document.querySelectorAll('#q-view-tabs .view-tab').forEach(function(b) {{
      var on = b.getAttribute('data-view-set') === v;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    }});
    var visCols = 0;
    table.querySelectorAll('thead th').forEach(function(th) {{
      if (!th.classList.contains('v-col') || v === 'all' ||
          (v === 'overview' && th.classList.contains('v-ov')) ||
          (v === 'latency' && th.classList.contains('v-lat')) ||
          (v === 'token' && th.classList.contains('v-tok'))) {{
        visCols += 1;
      }}
    }});
    if (visCols > 0) {{
      pairs.forEach(function(p) {{
        if (p.detail && p.detail.firstElementChild) p.detail.firstElementChild.colSpan = visCols;
      }});
    }}
  }}
  function toggleRow(row, forceOpen) {{
    var tid = row.getAttribute('data-target');
    if (!tid) return;
    var detail = document.getElementById(tid);
    if (!detail) return;
    var open = forceOpen !== undefined ? forceOpen : detail.hidden;
    detail.hidden = !open;
    row.classList.toggle('is-open', open);
    var btn = row.querySelector('.diag-toggle');
    if (btn) btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }}
  function sortPairs() {{
    var mode = state.sort;
    pairs.sort(function(a, b) {{
      if (mode === 'ret_desc') return numAttr(b.row, 'data-ret-ms') - numAttr(a.row, 'data-ret-ms');
      if (mode === 'local_ret_desc') return numAttr(b.row, 'data-local-ret-ms') - numAttr(a.row, 'data-local-ret-ms');
      if (mode === 'e2e_desc') return numAttr(b.row, 'data-e2e-s') - numAttr(a.row, 'data-e2e-s');
      if (mode === 'tok_logical_desc') {{
        return (numAttr(b.row, 'data-q-tok-logical') - numAttr(a.row, 'data-q-tok-logical'))
          || (numAttr(b.row, 'data-q-tok') - numAttr(a.row, 'data-q-tok'))
          || (numAttr(b.row, 'data-alloc-tok-logical') - numAttr(a.row, 'data-alloc-tok-logical'))
          || (numAttr(b.row, 'data-alloc-tok') - numAttr(a.row, 'data-alloc-tok'));
      }}
      if (mode === 'tok_desc') return (numAttr(b.row, 'data-q-tok') - numAttr(a.row, 'data-q-tok')) || (numAttr(b.row, 'data-q-tok-logical') - numAttr(a.row, 'data-q-tok-logical'));
      if (mode === 'alloc_tok_logical_desc') return (numAttr(b.row, 'data-alloc-tok-logical') - numAttr(a.row, 'data-alloc-tok-logical')) || (numAttr(b.row, 'data-alloc-tok') - numAttr(a.row, 'data-alloc-tok'));
      if (mode === 'alloc_tok_desc') return (numAttr(b.row, 'data-alloc-tok') - numAttr(a.row, 'data-alloc-tok')) || (numAttr(b.row, 'data-alloc-tok-logical') - numAttr(a.row, 'data-alloc-tok-logical'));
      if (mode === 'score_asc') return numAttr(a.row, 'data-score') - numAttr(b.row, 'data-score');
      return numAttr(a.row, 'data-orig-idx') - numAttr(b.row, 'data-orig-idx');
    }});
    var frag = document.createDocumentFragment();
    pairs.forEach(function(p) {{
      frag.appendChild(p.row);
      if (p.detail) frag.appendChild(p.detail);
    }});
    tbody.appendChild(frag);
  }}
  function applyFilters() {{
    var matched = [];
    pairs.forEach(function(p) {{
      var row = p.row;
      var show = true;
      if (state.mode === 'failed' && row.getAttribute('data-failed') !== '1') show = false;
      if (state.mode === 'slow' && row.getAttribute('data-slow') !== '1') show = false;
      if (state.diag && row.getAttribute('data-diag') !== state.diag) show = false;
      if (state.ds && row.getAttribute('data-ds') !== state.ds) show = false;
      if (state.topk && row.getAttribute('data-topk') !== state.topk) show = false;
      if (state.q && (row.getAttribute('data-search') || '').indexOf(state.q) === -1) show = false;
      if (show) {{
        matched.push(p);
      }} else {{
        row.hidden = true;
        toggleRow(row, false);
      }}
    }});
    lastMatched = matched;
    var total = matched.length;
    var ps = state.pageSize;
    var pages = ps > 0 ? Math.max(1, Math.ceil(total / ps)) : 1;
    if (state.page > pages) state.page = pages;
    if (state.page < 1) state.page = 1;
    var start = ps > 0 ? (state.page - 1) * ps : 0;
    var end = ps > 0 ? start + ps : total;
    matched.forEach(function(p, idx) {{
      var inPage = idx >= start && idx < end;
      p.row.hidden = !inPage;
      if (!inPage) toggleRow(p.row, false);
    }});
    var emptyRow = tbody.querySelector('tr.empty-filter-row');
    if (!emptyRow) {{
      emptyRow = document.createElement('tr');
      emptyRow.className = 'empty-filter-row';
      var colCount = table.querySelectorAll('thead th').length || 10;
      emptyRow.innerHTML = '<td colspan="' + colCount + '">没有匹配的题目，请调整筛选条件。</td>';
      tbody.appendChild(emptyRow);
    }}
    emptyRow.hidden = total > 0;
    var pager = document.getElementById('q-pager');
    var info = document.getElementById('q-pager-info');
    var prevBtn = document.getElementById('q-prev-page');
    var nextBtn = document.getElementById('q-next-page');
    if (pager) {{
      pager.style.display = pairs.length <= 25 && total <= 25 ? 'none' : 'flex';
    }}
    if (info) {{
      var shownLo = total ? start + 1 : 0;
      var shownHi = Math.min(total, end);
      info.textContent = '显示第 ' + shownLo + '–' + shownHi + ' 条 / 共 ' + total + ' 条匹配（第 ' + state.page + ' / ' + pages + ' 页）';
    }}
    if (prevBtn) prevBtn.disabled = state.page <= 1;
    if (nextBtn) nextBtn.disabled = state.page >= pages;
    syncReevalButton();
  }}
  function collectMatchedUniqueQids() {{
    var seen = {{}};
    var uniq = [];
    lastMatched.forEach(function(p) {{
      var row = p.row;
      var qid = (row.getAttribute('data-qid') || (row.querySelector('code') && row.querySelector('code').textContent) || '').trim();
      if (qid && !seen[qid]) {{
        seen[qid] = true;
        uniq.push(qid);
      }}
    }});
    return uniq;
  }}
  function syncReevalButton() {{
    var btn = document.getElementById('q-reeval-targeted');
    if (!btn || btn.hidden) return;
    var uniq = collectMatchedUniqueQids();
    btn.disabled = uniq.length === 0;
    btn.textContent = uniq.length > 100
      ? ('用当前筛选的前 100 / ' + uniq.length + ' 题发起定向复测 →')
      : ('用当前筛选的 ' + uniq.length + ' 题发起定向复测 →');
    btn.dataset.qids = uniq.slice(0, 100).join(',');
  }}
  function csvCell(val) {{
    var s = String(val == null ? '' : val).replace(/\\s+/g, ' ').trim();
    if (/^[=+\\-@]/.test(s) && !/^[-+]?\\d+(?:[.,]\\d+)?$/.test(s)) s = "'" + s;
    if (/[",\\r\\n]/.test(s)) return '"' + s.replace(/"/g, '""') + '"';
    return s;
  }}
  function exportCsv() {{
    var headers = [];
    table.querySelectorAll('thead th').forEach(function(th) {{
      headers.push(csvCell(th.textContent));
    }});
    var lines = [headers.join(',')];
    lastMatched.forEach(function(p) {{
      var cells = [];
      for (var i = 0; i < p.row.children.length; i++) {{
        var td = p.row.children[i];
        var raw = td.hasAttribute('data-csv') ? td.getAttribute('data-csv') : td.textContent;
        cells.push(csvCell(raw));
      }}
      lines.push(cells.join(','));
    }});
    var blob = new Blob(['\\uFEFF' + lines.join('\\r\\n')], {{type: 'text/csv;charset=utf-8;'}});
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = 'daily_eval_questions_' + (table.getAttribute('data-run-id') || 'report') + '.csv';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function() {{ URL.revokeObjectURL(url); }}, 1000);
  }}
  function setActiveChip(el) {{
    document.querySelectorAll('#q-toolbar .chip-group .chip').forEach(function(c) {{
      c.classList.toggle('active', c === el);
    }});
  }}
  table.addEventListener('click', function(e) {{
    if (e.target.closest('tr.diag-row')) return;
    var row = e.target.closest('tr.q-row[data-target]');
    if (row) toggleRow(row);
  }});
  var vt = document.getElementById('q-view-tabs');
  if (vt) {{
    vt.addEventListener('click', function(e) {{
      var btn = e.target.closest('button.view-tab[data-view-set]');
      if (btn) setView(btn.getAttribute('data-view-set'));
    }});
  }}
  var expBtn = document.getElementById('q-export-csv');
  if (expBtn) expBtn.addEventListener('click', exportCsv);
  var isConsole = !!document.querySelector('meta[name="mem2-console"]');
  var consoleTaskMeta = document.querySelector('meta[name="mem2-console-task"]');
  var consoleRouteMeta = document.querySelector('meta[name="mem2-console-route"]');
  var consoleTaskId = consoleTaskMeta ? (consoleTaskMeta.getAttribute('content') || '').trim() : '';
  if (isConsole && consoleRouteMeta && consoleRouteMeta.getAttribute('content') === 'task') {{
    var crumbEl = document.querySelector('.topbar .breadcrumbs');
    if (crumbEl) {{
      var curNode = crumbEl.querySelector('.crumb-cur');
      var curTxt = curNode ? curNode.textContent : '';
      crumbEl.innerHTML = '';
      var aTasks = document.createElement('a');
      aTasks.href = '/#/tasks';
      aTasks.textContent = '任务管理';
      crumbEl.appendChild(aTasks);
      if (consoleTaskId) {{
        var sep1 = document.createElement('span');
        sep1.className = 'sep';
        sep1.textContent = '/';
        var aDetail = document.createElement('a');
        aDetail.href = '/#/task/' + encodeURIComponent(consoleTaskId);
        aDetail.textContent = '任务详情';
        crumbEl.appendChild(sep1);
        crumbEl.appendChild(aDetail);
      }}
      if (curTxt) {{
        var sep2 = document.createElement('span');
        sep2.className = 'sep';
        sep2.textContent = '/';
        var curSpan = document.createElement('span');
        curSpan.className = 'crumb-cur';
        curSpan.textContent = curTxt;
        crumbEl.appendChild(sep2);
        crumbEl.appendChild(curSpan);
      }}
    }}
  }}
  var reevalBtn = document.getElementById('q-reeval-targeted');
  if (reevalBtn && isConsole) {{
    reevalBtn.hidden = false;
    reevalBtn.addEventListener('click', function() {{
      var qids = reevalBtn.dataset.qids || collectMatchedUniqueQids().slice(0, 100).join(',');
      if (qids) window.open('/#/launch?query_ids=' + encodeURIComponent(qids), '_blank', 'noopener,noreferrer');
    }});
    syncReevalButton();
  }}
  if (isConsole && table.getAttribute('data-subject-type') === 'agent_memory') {{
    var attachMemoryLinks = function(taskId) {{
      if (!taskId) return;
      var slots = table.querySelectorAll('.q-mem-links[data-hid]');
      var histSeenQids = {{}};
      var histCounts = {{}};
      slots.forEach(function(s) {{
        var h = s.getAttribute('data-hid') || '';
        var q = s.getAttribute('data-qid') || '';
        if (!h) return;
        if (!histSeenQids[h]) histSeenQids[h] = {{}};
        var qk = q || ('_slot_' + Object.keys(histSeenQids[h]).length);
        if (!histSeenQids[h][qk]) {{
          histSeenQids[h][qk] = true;
          histCounts[h] = (histCounts[h] || 0) + 1;
        }}
      }});
      slots.forEach(function(slot) {{
        var hid = slot.getAttribute('data-hid') || '';
        var qid = slot.getAttribute('data-qid') || '';
        if (!hid) return;
        var a = document.createElement('a');
        a.className = 'chip';
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.href = '/#/storage?task=' + encodeURIComponent(taskId) + '&history=' + encodeURIComponent(hid) + (qid ? '&query=' + encodeURIComponent(qid) : '');
        a.textContent = '查看该样本记忆 ↗';
        a.style.textDecoration = 'none';
        var note = document.createElement('span');
        note.style.marginLeft = '8px';
        note.style.fontSize = '0.78rem';
        note.style.color = 'var(--muted, #71717a)';
        var cnt = histCounts[hid] || 1;
        note.textContent = cnt > 1 ? ('对话样本 ' + hid + '（共 ' + cnt + ' 题共用同一记忆库）') : ('对话样本 ' + hid + '（独立记忆库 · 1 对 1）');
        slot.innerHTML = '';
        slot.style.margin = '6px 0';
        slot.appendChild(a);
        slot.appendChild(note);
        slot.hidden = false;
      }});
    }};
    var directMatch = /^\\/reports\\/([0-9a-f]{{32}})(?:\\/|$)/.exec(location.pathname);
    var resolvedTaskId = consoleTaskId || (directMatch ? directMatch[1] : '');
    if (resolvedTaskId) {{
      attachMemoryLinks(resolvedTaskId);
    }}
  }}
  var tb = document.getElementById('q-toolbar');
  if (tb) {{
    tb.addEventListener('click', function(e) {{
      var chip = e.target.closest('button.chip');
      if (!chip || chip.id === 'q-export-csv' || chip.id === 'q-reeval-targeted') return;
      var bulk = chip.getAttribute('data-bulk');
      if (bulk) {{
        var open = bulk === 'expand';
        var selRows = open ? 'tr.q-failed' : 'tr.q-row[data-target]';
        table.querySelectorAll(selRows).forEach(function(r) {{
          if (!r.hidden) toggleRow(r, open);
        }});
        return;
      }}
      var mode = chip.getAttribute('data-filter-mode');
      var diag = chip.getAttribute('data-filter-diag');
      if (mode) {{ state.mode = mode; state.diag = ''; state.page = 1; setActiveChip(chip); applyFilters(); }}
      else if (diag) {{ state.mode = 'all'; state.diag = diag; state.page = 1; setActiveChip(chip); applyFilters(); }}
    }});
    var sel = document.getElementById('q-ds-filter');
    if (sel) sel.addEventListener('change', function() {{ state.ds = sel.value; state.page = 1; applyFilters(); }});
    var sortEl = document.getElementById('q-sort');
    if (sortEl) sortEl.addEventListener('change', function() {{ state.sort = sortEl.value; state.page = 1; sortPairs(); applyFilters(); }});
    var inp = document.getElementById('q-search');
    if (inp) inp.addEventListener('input', function() {{ state.q = inp.value.trim().toLowerCase(); state.page = 1; applyFilters(); }});
  }}
  var psEl = document.getElementById('q-page-size');
  if (psEl) psEl.addEventListener('change', function() {{ state.pageSize = parseInt(psEl.value, 10) || 0; state.page = 1; applyFilters(); }});
  var prevEl = document.getElementById('q-prev-page');
  if (prevEl) prevEl.addEventListener('click', function() {{ if (state.page > 1) {{ state.page -= 1; applyFilters(); }} }});
  var nextEl = document.getElementById('q-next-page');
  if (nextEl) nextEl.addEventListener('click', function() {{ state.page += 1; applyFilters(); }});
  document.querySelectorAll('tr.diag-sum-row').forEach(function(r) {{
    r.addEventListener('click', function() {{
      var code = r.getAttribute('data-jump-diag');
      state.ds = ''; state.q = ''; state.page = 1;
      var dsEl = document.getElementById('q-ds-filter'); if (dsEl) dsEl.value = '';
      var qEl = document.getElementById('q-search'); if (qEl) qEl.value = '';
      var chip = null;
      document.querySelectorAll('#q-toolbar .chip[data-filter-diag]').forEach(function(c) {{
        if (!chip && c.getAttribute('data-filter-diag') === code) chip = c;
      }});
      if (chip) chip.click();
      var anchor = document.getElementById('q-toolbar') || table;
      anchor.scrollIntoView({{behavior: 'smooth', block: 'start'}});
    }});
  }});
  document.querySelectorAll('button[data-jump-sort]').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      var targetSort = btn.getAttribute('data-jump-sort') || 'default';
      var targetView = btn.getAttribute('data-jump-view') || '';
      if (targetView) setView(targetView);
      var allChip = document.querySelector('#q-toolbar .chip[data-filter-mode="all"]');
      if (allChip) setActiveChip(allChip);
      state.mode = 'all'; state.diag = ''; state.ds = ''; state.q = ''; state.sort = targetSort; state.page = 1;
      var dsEl = document.getElementById('q-ds-filter'); if (dsEl) dsEl.value = '';
      var qEl = document.getElementById('q-search'); if (qEl) qEl.value = '';
      var sEl = document.getElementById('q-sort'); if (sEl) sEl.value = targetSort;
      sortPairs(); applyFilters();
      (document.getElementById('q-toolbar') || table).scrollIntoView({{behavior: 'smooth', block: 'start'}});
    }});
  }});
  document.querySelectorAll('.hotspot-qid[data-jump-qid]').forEach(function(el) {{
    el.addEventListener('click', function() {{
      var ds = el.getAttribute('data-jump-ds') || '';
      var qid = el.getAttribute('data-jump-qid') || '';
      var topk = el.getAttribute('data-jump-topk') || '';
      var targetView = el.getAttribute('data-jump-view') || '';
      if (targetView && state.view !== 'all') setView(targetView);
      var allChip = document.querySelector('#q-toolbar .chip[data-filter-mode="all"]');
      if (allChip) setActiveChip(allChip);
      state.mode = 'all'; state.diag = ''; state.ds = ''; state.q = '';
      var dsEl = document.getElementById('q-ds-filter'); if (dsEl) dsEl.value = '';
      var qEl = document.getElementById('q-search'); if (qEl) qEl.value = '';
      var matchIdx = -1;
      for (var i = 0; i < pairs.length; i++) {{
        var r = pairs[i].row;
        if (r.getAttribute('data-qid') === qid && (!ds || r.getAttribute('data-ds') === ds) && (!topk || r.getAttribute('data-topk') === topk)) {{
          matchIdx = i;
          break;
        }}
      }}
      if (matchIdx === -1) {{
        for (var j = 0; j < pairs.length; j++) {{
          if (pairs[j].row.getAttribute('data-qid') === qid) {{ matchIdx = j; break; }}
        }}
      }}
      state.page = (matchIdx >= 0 && state.pageSize > 0) ? (Math.floor(matchIdx / state.pageSize) + 1) : 1;
      applyFilters();
      var targetRow = matchIdx >= 0 ? pairs[matchIdx].row : null;
      if (targetRow) {{
        toggleRow(targetRow, true);
        targetRow.scrollIntoView({{behavior: 'smooth', block: 'center'}});
      }} else {{
        (document.getElementById('q-toolbar') || table).scrollIntoView({{behavior: 'smooth', block: 'start'}});
      }}
    }});
  }});
  setView('overview');
  applyFilters();
  if (/^\\/reports\\/[a-f0-9]{{32}}$/.test(location.pathname || '')) {{
    document.querySelectorAll('footer a[href]').forEach(function(a) {{
      var h = a.getAttribute('href') || '';
      if (/^daily_eval_report\\.(json|md|html)$/.test(h)) {{
        a.setAttribute('href', location.pathname + '/' + h);
      }}
    }});
  }}
}})();
</script>
</body></html>
"""


def write_daily_report(
    report: Mapping[str, Any], output_dir: str | Path
) -> dict[str, str]:
    root = Path(output_dir)
    json_path = root / REPORT_FILENAMES[0]
    md_path = root / REPORT_FILENAMES[1]
    html_path = root / REPORT_FILENAMES[2]
    _atomic_write_text(
        json_path,
        json.dumps(sanitize_json_value(report), ensure_ascii=False, indent=2, allow_nan=False) + "\n",
    )
    _atomic_write_text(md_path, render_daily_report_markdown(report))
    config_path = root / CONFIG_FILENAME
    _atomic_write_text(config_path, render_report_config(report, root))
    _atomic_write_text(html_path, render_daily_report_html(report))
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
        "html_path": str(html_path.resolve()),
        "config_path": str(config_path.resolve()),
    }


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _load_canonical_fixtures(
    canonical_dir: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    histories: dict[str, dict[str, Any]] = {}
    queries: dict[str, dict[str, Any]] = {}
    for path in sorted((canonical_dir / "histories").glob("*.json")):
        doc = _read_json(path)
        hid = str(doc["history"]["history_id"])
        histories[hid] = doc
    for path in sorted((canonical_dir / "queries").glob("*.json")):
        doc = _read_json(path)
        qid = str(doc["query"]["query_id"])
        queries[qid] = doc
    return histories, queries


def _questions_from_docs(
    query_docs: Mapping[str, Mapping[str, Any]],
    history_docs: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[QuestionInfo, ...]:
    items = []
    for qid in sorted(query_docs):
        doc = query_docs[qid]
        q = doc["query"]
        ev = q.get("evaluation") or {}
        hid = str(q["history_id"])
        evidence_ids = tuple(
            str(x) for x in (q.get("evidence_event_ids") or ()) if str(x)
        )
        answer_sessions = tuple(
            str(x) for x in (q.get("answer_session_ids") or ()) if str(x)
        )
        gold_events = extract_gold_events(
            (history_docs or {}).get(hid),
            evidence_ids,
            answer_sessions,
            sanitize=_redact_public_text,
        )
        items.append(
            QuestionInfo(
                query_id=qid,
                source_id=str(doc["source_id"]),
                history_id=hid,
                canonical_family=str(q.get("canonical_family", "")),
                raw_family=str(q.get("raw_family", "")),
                question=str(q.get("question", "")),
                question_time=str(q.get("question_time") or ""),
                reference_answers=tuple(
                    str(x) for x in (ev.get("reference_answers") or ())
                ),
                rubric_items=tuple(str(x) for x in (ev.get("rubric_items") or ())),
                options=tuple(str(x) for x in (ev.get("answer_options") or ())),
                evidence_event_ids=evidence_ids,
                answer_session_ids=answer_sessions,
                gold_events=gold_events,
            )
        )
    return tuple(items)


_NATIVE_SUT_DISPLAY_NAMES = {
    "resurface": "Resurface",
    "mnemotree": "mnemotree",
    "starwing": "Starwing",
    "mem0": "Mem0",
    "zep": "Zep",
}


def _is_jiuwen_sut_name(name: str) -> bool:
    norm = name.strip().lower()
    return (
        not norm
        or norm in {"jiuwen", "agent_memory", "baseline"}
        or norm.startswith("jiuwen-")
        or norm.startswith("jiuwen_")
    )


def _load_master_native_identity(root: Path) -> dict[str, Any]:
    """Load optional master run_canonical_eval identity payload if present."""
    for candidate in (
        root / "method-identity.json",
        root / "identity.json",
        root / "runtime" / "identity.json",
        root / "runtime" / "method-identity.json",
    ):
        if not candidate.is_file():
            continue
        try:
            doc = _read_json(candidate)
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(doc, Mapping) and (
            isinstance(doc.get("method_manifest"), Mapping)
            or isinstance(doc.get("release_identity"), Mapping)
        ):
            return dict(doc)
    return {}


def _contexts_from_retrieval_record(
    retrieval: Mapping[str, Any],
    *,
    base: Path,
    units_by_id: Mapping[str, Mapping[str, Any]] | None,
    top_k: int,
) -> tuple[dict[str, Any], ...]:
    """Extract normalized contexts from master canonical schema v4 row['retrieval']."""
    source: Mapping[str, Any] = retrieval
    ranked_items = source.get("ranked_items")
    contents = source.get("contents")
    if not (isinstance(ranked_items, list) and ranked_items) and not (
        isinstance(contents, list) and contents
    ):
        artifact_rel = source.get("artifact_path")
        if isinstance(artifact_rel, str) and artifact_rel.strip():
            snap_path = base / "artifacts" / artifact_rel
            if snap_path.is_file():
                try:
                    snap_doc = _read_json(snap_path)
                    if isinstance(snap_doc, Mapping):
                        source = snap_doc
                        ranked_items = source.get("ranked_items")
                        contents = source.get("contents")
                except (OSError, ValueError, TypeError):
                    pass

    events_by_item = source.get("events_by_item") or ()
    sessions_by_item = source.get("context_session_ids") or ()

    if isinstance(ranked_items, list) and ranked_items:
        dict_items = [item for item in ranked_items if isinstance(item, Mapping)]
        if dict_items:
            return normalize_agent_memory_contexts(
                dict_items,
                events_by_item=events_by_item,
                sessions_by_item=sessions_by_item,
                units_by_id=units_by_id,
                top_k=top_k,
                sanitize=_redact_public_text,
                keep_full_content=True,
            )

    if isinstance(contents, list) and contents:
        ranked_ids = source.get("ranked_unit_ids")
        id_list = ranked_ids if isinstance(ranked_ids, list) else []
        synth_items = [
            {
                "unit_id": str(id_list[i]) if i < len(id_list) else "",
                "content": str(text),
            }
            for i, text in enumerate(contents)
        ]
        return normalize_agent_memory_contexts(
            synth_items,
            events_by_item=events_by_item,
            sessions_by_item=sessions_by_item,
            units_by_id=units_by_id,
            top_k=top_k,
            sanitize=_redact_public_text,
            keep_full_content=True,
        )
    return ()


def _telemetry_events_from_api_audit(
    audit_path: Path,
    *,
    kind: str,
    src: str,
    hid: str,
    qid: str | None,
    cutoffs: tuple[int, ...],
) -> list[TelemetryEvent]:
    """Adapt master model_access api_audit.jsonl records into TelemetryEvent rows."""
    events: list[TelemetryEvent] = []
    for row in _iter_jsonl(audit_path):
        if row.get("event") != "model_call_attempt":
            continue
        stage = str(row.get("stage") or row.get("category") or "").strip()
        if not stage:
            continue
        if kind == "history_build":
            phase = "history_build"
        elif stage == "embedding":
            phase = "retrieval"
        elif stage in ("answer", "judge"):
            phase = stage
        else:
            phase = STAGE_TO_PHASE.get(stage, "retrieval")

        cache_status = str(row.get("cache_status") or "bypass").strip().lower()
        status_ok = str(row.get("status") or "").strip().lower() in {
            "success",
            "succeeded",
            "completed",
            "ok",
        }
        raw_http = row.get("http_status")
        http_status = (
            int(raw_http)
            if isinstance(raw_http, int) and not isinstance(raw_http, bool)
            else (200 if status_ok else 500)
        )
        usage = row.get("usage") if isinstance(row.get("usage"), Mapping) else {}
        wall_ms = row.get("elapsed_ms")
        if not isinstance(wall_ms, (int, float)):
            wall_ms = row.get("wall_ms")

        if stage == "embedding":
            input_count = max(1, int(row.get("input_count") or 1))
            if cache_status == "hit":
                lookups, hits, misses, bypass = input_count, input_count, 0, 0
                upstream, upstream_items = 0, 0
                eff_usage: dict[str, Any] = {}
                cached_usage: dict[str, Any] = dict(usage)
            elif cache_status == "miss":
                lookups, hits, misses, bypass = input_count, 0, input_count, 0
                upstream, upstream_items = 1, input_count
                eff_usage = dict(usage)
                cached_usage = {}
            else:
                lookups, hits, misses, bypass = 0, 0, 0, input_count
                upstream, upstream_items = 1, input_count
                eff_usage = dict(usage)
                cached_usage = {}
            adapted: dict[str, Any] = {
                "stage": stage,
                "phase": phase,
                "status": http_status,
                "lookups": lookups,
                "hits": hits,
                "misses": misses,
                "bypass": bypass,
                "upstream": upstream,
                "upstream_items": upstream_items,
                "usage": eff_usage,
                "cached_usage": cached_usage,
            }
        else:
            if cache_status == "hit":
                lookups, hits, misses, bypass, upstream = 1, 1, 0, 0, 0
                eff_usage = {}
                cached_usage = dict(usage)
            elif cache_status == "miss":
                lookups, hits, misses, bypass, upstream = 1, 0, 1, 0, 1
                eff_usage = dict(usage)
                cached_usage = {}
            else:
                lookups, hits, misses, bypass, upstream = 0, 0, 0, 1, 1
                eff_usage = dict(usage)
                cached_usage = {}
            adapted = {
                "stage": stage,
                "phase": phase,
                "status": http_status,
                "lookups": lookups,
                "hits": hits,
                "misses": misses,
                "bypass": bypass,
                "upstream": upstream,
                "usage": eff_usage,
                "cached_usage": cached_usage,
            }
        if isinstance(wall_ms, (int, float)):
            adapted["wall_ms"] = float(wall_ms)

        top_k_val = row.get("top_k")
        if top_k_val is None and phase in ("answer", "judge") and len(cutoffs) == 1:
            top_k_val = cutoffs[0]
        row_qid = row.get("query_id") or qid
        events.append(
            TelemetryEvent(
                stage=stage,
                phase=phase,
                source_id=str(row.get("source_id") or src),
                history_id=str(row.get("history_id") or hid),
                query_id=str(row_qid) if row_qid else None,
                top_k=int(top_k_val) if top_k_val is not None else None,
                raw=adapted,
            )
        )
    return events


def _telemetry_events_from_sut_observations(
    observations: Any,
    *,
    phase: str,
    src: str,
    hid: str,
    qid: str | None = None,
) -> list[TelemetryEvent]:
    """Adapt HTTP SUT observation usage rows when neither cache-events nor api_audit exists."""
    if not isinstance(observations, list):
        return []
    events: list[TelemetryEvent] = []
    for obs in observations:
        if not isinstance(obs, Mapping):
            continue
        usage_status = str(obs.get("usage_status") or "").strip().lower()
        if usage_status == "not_applicable":
            continue
        usage = obs.get("usage")
        if not isinstance(usage, Mapping) or not usage:
            continue
        work_kind = str(obs.get("work_kind") or "").strip().lower()
        if "embed" in work_kind:
            stage = "embedding"
        elif work_kind in STAGE_TO_PHASE:
            stage = work_kind
        else:
            stage = "extract" if phase == "history_build" else "query_rewrite"
        obs_meta = obs.get("metadata") if isinstance(obs.get("metadata"), Mapping) else {}
        meta_cache = str(obs_meta.get("cache_status") or "").strip().lower()
        is_hit = usage_status == "cache" or meta_cache == "hit"
        is_miss = (not is_hit) and meta_cache == "miss"
        state_ok = str(obs.get("state") or "succeeded").strip().lower() in {
            "success",
            "succeeded",
            "completed",
            "ok",
        }
        adapted: dict[str, Any] = {
            "stage": stage,
            "phase": phase,
            "status": 200 if state_ok else 500,
            "lookups": 1 if (is_hit or is_miss) else 0,
            "hits": 1 if is_hit else 0,
            "misses": 1 if is_miss else 0,
            "bypass": 0 if (is_hit or is_miss) else 1,
            "upstream": 0 if is_hit else 1,
            "usage": {} if is_hit else dict(usage),
            "cached_usage": dict(usage) if is_hit else {},
        }
        if stage == "embedding":
            adapted["upstream_items"] = 0 if is_hit else 1
        if isinstance(obs.get("duration_ms"), (int, float)):
            adapted["wall_ms"] = float(obs["duration_ms"])
        events.append(
            TelemetryEvent(
                stage=stage,
                phase=phase,
                source_id=src,
                history_id=hid,
                query_id=qid,
                top_k=None,
                raw=adapted,
            )
        )
    return events


def _discover_worker_job_rows(
    run: Path,
) -> list[tuple[str, str, str, str | None, str, str | None]]:
    """Fallback job discovery directly from canonical-worker/ when run_store is absent."""
    rows: list[tuple[str, str, str, str | None, str, str | None]] = []
    cw_root = run / "canonical-worker"
    if not cw_root.is_dir():
        return rows
    for kind in ("history_build", "query_eval"):
        kind_dir = cw_root / kind
        if not kind_dir.is_dir():
            continue
        for job_dir in sorted(p for p in kind_dir.iterdir() if p.is_dir()):
            job_id = job_dir.name
            hid = ""
            qid: str | None = None
            status = "unknown"
            if kind == "history_build" and (job_dir / "add_metrics.json").is_file():
                try:
                    am = _read_json(job_dir / "add_metrics.json")
                    hid = str(am.get("history_id") or "")
                    st = str(am.get("status") or "").strip().lower()
                    if st in {"completed", "succeeded"}:
                        status = "succeeded"
                    elif st:
                        status = st
                except (OSError, ValueError, TypeError):
                    pass
            elif kind == "query_eval":
                for fname in ("query_execution.json", "outcome.json"):
                    fpath = job_dir / fname
                    if not fpath.is_file():
                        continue
                    try:
                        doc = _read_json(fpath)
                        hid = hid or str(doc.get("history_id") or "")
                        if qid is None and doc.get("query_id"):
                            qid = str(doc["query_id"])
                        if status == "unknown" and doc.get("status"):
                            status = str(doc["status"])
                    except (OSError, ValueError, TypeError):
                        continue
                if not hid or qid is None:
                    for audit_row in _iter_jsonl(job_dir / "api_audit.jsonl"):
                        hid = hid or str(audit_row.get("history_id") or "")
                        if qid is None and audit_row.get("query_id"):
                            qid = str(audit_row["query_id"])
                        if hid and qid is not None:
                            break
            rows.append((job_id, kind, hid, qid, status, None))
    return rows


def _mcp_report_rows(subject):
    if subject.get("access_mode") != "mcp":
        return []
    calls = subject.get("mcp_calls", {})
    return [["接入方式", "MCP 独立服务 · Streamable HTTP"],
            ["运行时发现工具数", str(calls.get("available_tools", 0))],
            ["成功工具调用", " · ".join(f"{k} × {n}" for k, n in calls.get("succeeded", {}).items()) or "无记录"]]


def collect_agent_memory_run(
    run_dir: str | Path,
    *,
    include: Sequence[str | Path] = (),
    run_spec_override: Mapping[str, Any] | None = None,
) -> SubjectRunData:
    """Collect canonical metrics and per-question telemetry from a canonical evaluation run.

    Supports both local-mini8 runs (with run-spec.json / mini8-run.json / cache-events.jsonl)
    and master native multi-SUT runs produced by run_canonical_eval.py (jiuwen arms as well as
    third-party HTTP SUTs such as resurface, mnemotree, and starwing).
    """
    root = Path(run_dir).resolve()
    attempts = [root, *[Path(item).resolve() for item in include]]
    spec = dict(run_spec_override or {})
    if not spec and (root / "run-spec.json").is_file():
        loaded_spec = _safe_read_json(root / "run-spec.json", {})
        if isinstance(loaded_spec, Mapping):
            spec = dict(loaded_spec)
    raw_identity = _safe_read_json(root / "mini8-run.json", {})
    identity = raw_identity if isinstance(raw_identity, Mapping) else {}
    native_identity = _load_master_native_identity(root)
    raw_cache_dep = _safe_read_json(root / "cache-deployment.json", {})
    cache_dep = raw_cache_dep if isinstance(raw_cache_dep, Mapping) else {}
    raw_manifest = _safe_read_json(root / "mini8-selection-manifest.json", {})
    manifest = raw_manifest if isinstance(raw_manifest, Mapping) else {}

    canonical_dir = root / "artifacts" / "canonical"
    raw_selection = _safe_read_json(canonical_dir / "selection.json", {})
    selection_doc = raw_selection if isinstance(raw_selection, Mapping) else {}
    raw_launcher = _safe_read_json(root / "runtime" / "canonical-launcher.json", {})
    launcher_doc = raw_launcher if isinstance(raw_launcher, Mapping) else {}
    history_docs, query_docs = _load_canonical_fixtures(canonical_dir)
    questions = _questions_from_docs(query_docs, history_docs)
    source_by_history = {
        hid: str(doc["source_id"]) for hid, doc in history_docs.items()
    }

    # Load history-builds provenance & persisted units (for extraction_loss & timestamp inspection)
    history_build_indexes: dict[str, dict[str, Any]] = {}
    observed_sut_spec: dict[str, Any] = {}
    for attempt in attempts:
        hb_dir = attempt / "artifacts" / "canonical" / "history-builds"
        if not hb_dir.is_dir():
            continue
        for hb_path in sorted(hb_dir.glob("*.json")):
            try:
                hb_doc = _read_json(hb_path)
                hid = str(hb_doc.get("history_id") or "")
                if (
                    not observed_sut_spec
                    and isinstance(hb_doc.get("sut_spec"), Mapping)
                    and hb_doc["sut_spec"]
                ):
                    observed_sut_spec = dict(hb_doc["sut_spec"])
                if hid and hid not in history_build_indexes:
                    history_build_indexes[hid] = extract_history_build_index(
                        hb_doc, sanitize=_redact_public_text
                    )
            except (OSError, ValueError, TypeError):
                continue

    # Load full-text retrieved contexts from worker query_execution.json (preferred over
    # truncated retrieved_contexts in query-results/*.json; for retries prefer succeeded/latest).
    worker_contexts_by_qid: dict[str, tuple[dict[str, Any], ...]] = {}
    worker_contexts_rank: dict[str, tuple[int, float]] = {}
    for attempt in attempts:
        qe_root = attempt / "canonical-worker" / "query_eval"
        if not qe_root.is_dir():
            continue
        for qe_path in sorted(qe_root.glob("*/query_execution.json")):
            try:
                qe_doc = _read_json(qe_path)
                qe_qid = str(qe_doc.get("query_id") or "")
                qe_hid = str(qe_doc.get("history_id") or "")
                ranked_items = qe_doc.get("ranked_items")
                if not qe_qid or not isinstance(ranked_items, list):
                    continue
                cutoffs_map = qe_doc.get("cutoffs")
                has_succeeded = (
                    1
                    if isinstance(cutoffs_map, Mapping)
                    and any(
                        isinstance(c_row, Mapping)
                        and isinstance(c_row.get("evaluation"), Mapping)
                        and c_row["evaluation"].get("status") == "succeeded"
                        for c_row in cutoffs_map.values()
                    )
                    else 0
                )
                mtime = qe_path.stat().st_mtime
                priority = (has_succeeded, mtime)
                prev_priority = worker_contexts_rank.get(qe_qid)
                if prev_priority is not None and prev_priority >= priority:
                    continue
                units_by_id = (history_build_indexes.get(qe_hid) or {}).get(
                    "units_by_id"
                )
                worker_contexts_by_qid[qe_qid] = normalize_agent_memory_contexts(
                    ranked_items,
                    events_by_item=qe_doc.get("events_by_item") or (),
                    sessions_by_item=qe_doc.get("context_session_ids") or (),
                    units_by_id=units_by_id,
                    sanitize=_redact_public_text,
                    keep_full_content=True,
                )
                worker_contexts_rank[qe_qid] = priority
            except (OSError, ValueError, TypeError):
                continue

    # Determine cutoffs
    spec_cg = (
        spec.get("config_group")
        if isinstance(spec.get("config_group"), Mapping)
        else {}
    )
    raw_cutoffs = spec_cg.get("cutoffs") or spec.get("scored_cutoffs")
    observed_cutoffs: set[int] = set()
    observed_feature_arms: list[str] = []

    # Read outcomes from query-results (and qa-recovery/artifacts if present)
    outcomes_by_key: dict[tuple[str, int], CutoffOutcome] = {}
    questions_by_stem: dict[str, QuestionInfo] = {}
    questions_by_id: dict[str, QuestionInfo] = {}
    for q in questions:
        questions_by_id[q.query_id] = q
        questions_by_stem[q.query_id] = q
        questions_by_stem[hashlib.sha256(q.query_id.encode("utf-8")).hexdigest()[:24]] = q
        # CanonicalLauncher names files using canonical_sha256({"schema_version": 1, "query_id": query_id}).
        canonical_stem = hashlib.sha256(
            json.dumps(
                {"query_id": q.query_id, "schema_version": 1},
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        questions_by_stem[canonical_stem] = q
        safe_qid = re.sub(r"[^A-Za-z0-9._-]+", "_", q.query_id).strip("_")
        if safe_qid:
            questions_by_stem[safe_qid] = q
    corrupt_by_qid: dict[str, str] = {}
    search_roots = list(attempts)
    for attempt in list(attempts):
        if (
            attempt / "qa-recovery" / "artifacts" / "canonical" / "query-results"
        ).is_dir():
            search_roots.append(attempt / "qa-recovery")
    for base in search_roots:
        qr_dir = base / "artifacts" / "canonical" / "query-results"
        if not qr_dir.is_dir():
            continue
        for path in sorted(qr_dir.glob("*.json")):
            try:
                payload = _read_json(path)
                if not isinstance(payload, Mapping):
                    raise ValueError("query-result payload is not a JSON object")
                cutoffs_map = payload.get("cutoffs")
                if cutoffs_map is not None and not isinstance(cutoffs_map, Mapping):
                    raise ValueError("query-result cutoffs must be a JSON object")
            except (OSError, ValueError) as exc:
                matched_q = questions_by_stem.get(path.stem)
                if matched_q is not None:
                    corrupt_by_qid[matched_q.query_id] = (
                        f"corrupt_artifact: {path.name}: {type(exc).__name__}"
                    )
                continue
            for depth_str, row in (cutoffs_map or {}).items():
                if not isinstance(row, Mapping):
                    continue
                try:
                    k = int(depth_str)
                except (TypeError, ValueError):
                    continue
                observed_cutoffs.add(k)
                ev = row.get("evaluation") or {}
                qid = str(ev.get("query_id", ""))
                if not qid:
                    continue
                ev_arm = str(ev.get("feature_arm") or "").strip()
                if ev_arm and ev_arm not in observed_feature_arms:
                    observed_feature_arms.append(ev_arm)
                key = (qid, k)
                if (
                    key in outcomes_by_key
                    and outcomes_by_key[key].status == "succeeded"
                ):
                    continue
                metrics = ev.get("metrics") or {}
                judge = row.get("judge") or {}
                answer = row.get("answer") or {}
                ret_ms = metrics.get("memory_retrieval_e2e_wall_ms")
                if ret_ms is None:
                    ret_ms = metrics.get("storage_recall_wall_ms")
                if ret_ms is None and isinstance(row.get("retrieval"), Mapping):
                    ret_ms = row["retrieval"].get("public_wall_ms")
                ans_ms = metrics.get("answer_latency_ms")
                jdg_ms = metrics.get("judge_latency_ms")
                actual_k = metrics.get("retrieved_context_count")
                hid_ev = str(ev.get("history_id", ""))
                units_by_id = (history_build_indexes.get(hid_ev) or {}).get(
                    "units_by_id"
                )
                worker_ctxs = worker_contexts_by_qid.get(qid)
                if worker_ctxs:
                    ctx_tuple = tuple(worker_ctxs[:k])
                elif isinstance(row.get("retrieval"), Mapping):
                    ctx_tuple = _contexts_from_retrieval_record(
                        row["retrieval"],
                        base=base,
                        units_by_id=units_by_id,
                        top_k=k,
                    )
                else:
                    raw_ctxs = payload.get("retrieved_contexts")
                    if isinstance(raw_ctxs, list) and raw_ctxs:
                        ctx_tuple = normalize_agent_memory_contexts(
                            raw_ctxs,
                            units_by_id=units_by_id,
                            top_k=k,
                            sanitize=_redact_public_text,
                            keep_full_content=True,
                        )
                    else:
                        ctx_tuple = ()
                outcomes_by_key[key] = CutoffOutcome(
                    query_id=qid,
                    source_id=str(ev.get("source_id", "")),
                    history_id=hid_ev,
                    top_k=k,
                    status=str(ev.get("status", "unknown")),
                    metric_name=str(ev.get("primary_metric_name", "")),
                    score=(
                        float(ev["primary_metric_value"])
                        if ev.get("primary_metric_value") is not None
                        else None
                    ),
                    passed=judge.get("passed")
                    if isinstance(judge, Mapping)
                    else ev.get("judge_passed"),
                    actual_k=int(actual_k) if actual_k is not None else None,
                    model_answer=str(answer.get("answer", ""))
                    if isinstance(answer, Mapping)
                    else "",
                    judge_rationale=str(judge.get("rationale", ""))
                    if isinstance(judge, Mapping)
                    else "",
                    error=str(row["error"]) if row.get("error") else None,
                    retrieval_seconds=(float(ret_ms) / 1000.0)
                    if ret_ms is not None
                    else None,
                    answer_seconds=(float(ans_ms) / 1000.0)
                    if ans_ms is not None
                    else None,
                    judge_seconds=(float(jdg_ms) / 1000.0)
                    if jdg_ms is not None
                    else None,
                    retrieved_contexts=ctx_tuple,
                )

    cutoffs = tuple(sorted(int(c) for c in (raw_cutoffs or observed_cutoffs or (50,))))
    for corrupt_qid, corrupt_err in corrupt_by_qid.items():
        matched_q = questions_by_id.get(corrupt_qid)
        if matched_q is None:
            continue
        for k in cutoffs:
            key = (corrupt_qid, k)
            if key not in outcomes_by_key or outcomes_by_key[key].status != "succeeded":
                outcomes_by_key[key] = CutoffOutcome(
                    query_id=matched_q.query_id,
                    source_id=matched_q.source_id,
                    history_id=matched_q.history_id,
                    top_k=k,
                    status="failed",
                    error=corrupt_err,
                )
    primary_cutoff = int(
        spec_cg.get("primary_cutoff") or (50 if 50 in cutoffs else cutoffs[-1])
    )

    # Scan run_store + worker folders for history build durations and cache/audit events
    history_build_seconds: dict[str, float] = {}
    history_status: dict[str, str] = {}
    history_turn_ack_ms: dict[str, list[float]] = {}
    history_turn_ready_ms: dict[str, list[float]] = {}
    history_deferred_wall_ms: dict[str, float] = {}
    history_has_queued_state: dict[str, bool] = {}
    history_write_reused: dict[str, bool] = {}
    history_selected_priority: dict[str, int] = {}
    all_events: list[TelemetryEvent] = []
    started_dts: list[datetime] = []
    ended_dts: list[datetime] = []

    for run in attempts:
        db_path = run / "runtime" / "run_store.sqlite3"
        job_rows: list[tuple[str, str, str, str | None, str, str | None]] = []
        if db_path.is_file():
            try:
                with closing(
                    sqlite3.connect(
                        db_path.resolve().as_uri() + "?mode=ro",
                        uri=True,
                        timeout=15.0,
                    )
                ) as db:
                    job_rows = list(
                        db.execute(
                            "SELECT job_id,kind,history_id,query_id,status,updated_at "
                            "FROM evaluation_jobs ORDER BY kind,history_id,query_id"
                        )
                    )
            except sqlite3.Error:
                job_rows = []
        if not job_rows and (run / "runtime" / "jobs").is_dir():
            # Fallback: discover from runtime/jobs/*.json
            for jf in sorted((run / "runtime" / "jobs").glob("*.json")):
                try:
                    raw_job = _read_json(jf)
                    j = raw_job.get("job") if isinstance(raw_job, Mapping) else {}
                    j = j if isinstance(j, Mapping) else {}
                except (OSError, ValueError):
                    continue
                job_rows.append(
                    (
                        str(j.get("job_id", jf.stem)),
                        str(j.get("kind", "")),
                        str(j.get("history_id", "")),
                        j.get("query_id"),
                        str(j.get("status", "unknown")),
                        j.get("updated_at"),
                    )
                )
        if not job_rows:
            job_rows = _discover_worker_job_rows(run)

        for job_id, kind, hid, qid, status, updated_at in job_rows:
            src = source_by_history.get(hid, "")
            folder = run / "canonical-worker" / kind / job_id
            claim_file = run / "runtime" / "jobs" / f"{job_id}.json"
            claim_doc = _safe_read_json(claim_file, {})
            claimed_str = (
                claim_doc.get("job", {}).get("updated_at")
                if isinstance(claim_doc, Mapping)
                and isinstance(claim_doc.get("job"), Mapping)
                else None
            )
            claimed_dt = _parse_iso_dt(claimed_str)
            ended_dt = (
                _parse_iso_dt(updated_at)
                if status in {"succeeded", "failed", "blocked", "cancelled"}
                else None
            )
            if claimed_dt:
                started_dts.append(claimed_dt)
            if ended_dt:
                ended_dts.append(ended_dt)

            add_metrics_doc: dict[str, Any] = {}
            if kind == "history_build":
                folder_wall_sec: float | None = None
                folder_ack_ms: list[float] = []
                folder_ready_ms: list[float] = []
                folder_deferred_ms: float | None = None
                folder_has_queued = False
                folder_reused = False
                add_metrics = folder / "add_metrics.json"
                if add_metrics.is_file():
                    raw_am = _safe_read_json(add_metrics)
                    if isinstance(raw_am, Mapping):
                        add_metrics_doc = dict(raw_am)
                    am_status = str(add_metrics_doc.get("status") or "").strip().lower()
                    if am_status == "reused":
                        folder_reused = True
                    wm = add_metrics_doc.get("wall_ms")
                    if is_finite_number(wm):
                        folder_wall_sec = float(wm) / 1000.0
                    raw_turns = add_metrics_doc.get("turns")
                    if isinstance(raw_turns, list):
                        for item in raw_turns:
                            if not isinstance(item, Mapping):
                                continue
                            if is_finite_number(item.get("wall_ms")):
                                folder_ack_ms.append(float(item["wall_ms"]))
                            if is_finite_number(item.get("completed_wall_ms")):
                                folder_ready_ms.append(
                                    float(item["completed_wall_ms"])
                                )
                            st_val = str(item.get("state") or "").strip().lower()
                            if st_val in {"queued", "pending", "accepted", "async"}:
                                folder_has_queued = True
                    dwm = add_metrics_doc.get("deferred_build_wall_ms")
                    if is_finite_number(dwm) and float(dwm) > 0:
                        folder_deferred_ms = float(dwm)
                if not folder_reused and not folder_ack_ms and (folder / "history-events.jsonl").is_file():
                    ev_ms = [
                        float(item["wall_ms"])
                        for item in _iter_jsonl(folder / "history-events.jsonl")
                        if item.get("state") == "written"
                        and is_finite_number(item.get("wall_ms"))
                    ]
                    if ev_ms:
                        folder_ack_ms.extend(ev_ms)
                        if folder_wall_sec is None:
                            folder_wall_sec = sum(ev_ms) / 1000.0
                if not folder_reused and folder_wall_sec is None and claimed_dt and ended_dt:
                    folder_wall_sec = max(0.0, (ended_dt - claimed_dt).total_seconds())

                # Never concatenate failed/partial attempts with a succeeded retry attempt,
                # and never let a later failed attempt overwrite a succeeded attempt's status.
                # Priority: non-reused succeeded (3) > reused succeeded (2) > failed/incomplete (1).
                cand_priority = (
                    3
                    if (status == "succeeded" and not folder_reused)
                    else (2 if (status == "succeeded" and folder_reused) else 1)
                )
                prev_priority = history_selected_priority.get(hid, 0)
                if cand_priority >= prev_priority:
                    history_selected_priority[hid] = cand_priority
                    history_status[hid] = status
                    history_write_reused[hid] = folder_reused
                    if folder_reused:
                        history_build_seconds.pop(hid, None)
                        history_turn_ack_ms.pop(hid, None)
                        history_turn_ready_ms.pop(hid, None)
                        history_deferred_wall_ms.pop(hid, None)
                        history_has_queued_state[hid] = False
                    else:
                        if folder_wall_sec is not None:
                            history_build_seconds[hid] = folder_wall_sec
                        else:
                            history_build_seconds.pop(hid, None)
                        history_turn_ack_ms[hid] = folder_ack_ms
                        history_turn_ready_ms[hid] = folder_ready_ms
                        if folder_deferred_ms is not None:
                            history_deferred_wall_ms[hid] = folder_deferred_ms
                        else:
                            history_deferred_wall_ms.pop(hid, None)
                        history_has_queued_state[hid] = folder_has_queued

            # Collect cache-events from worker folder (and optional qa-recovery/<job_id>);
            # fall back to master api_audit.jsonl (or HTTP SUT observations) when absent.
            receipt_dirs = [folder]
            rec_folder = run / "qa-recovery" / job_id
            if kind == "query_eval" and rec_folder.is_dir():
                receipt_dirs.append(rec_folder)
            collected_for_job = 0
            for receipt_dir in receipt_dirs:
                cache_ledger = receipt_dir / "cache-events.jsonl"
                if cache_ledger.is_file():
                    for row in _iter_jsonl(cache_ledger):
                        stage = str(row.get("stage", ""))
                        if kind == "history_build":
                            phase = "history_build"
                        elif stage == "embedding":
                            phase = "retrieval"
                        elif stage in ("answer", "judge"):
                            phase = stage
                        else:
                            phase = str(
                                row.get("phase")
                                or STAGE_TO_PHASE.get(stage, "retrieval")
                            )
                        top_k_val = row.get("top_k")
                        if (
                            top_k_val is None
                            and phase in ("answer", "judge")
                            and len(cutoffs) == 1
                        ):
                            top_k_val = cutoffs[0]
                        all_events.append(
                            TelemetryEvent(
                                stage=stage,
                                phase=phase,
                                source_id=str(row.get("source_id") or src),
                                history_id=str(row.get("history_id") or hid),
                                query_id=str(row.get("query_id") or qid)
                                if (row.get("query_id") or qid)
                                else None,
                                top_k=int(top_k_val) if top_k_val is not None else None,
                                raw=row,
                            )
                        )
                        collected_for_job += 1
                elif (receipt_dir / "api_audit.jsonl").is_file():
                    audit_events = _telemetry_events_from_api_audit(
                        receipt_dir / "api_audit.jsonl",
                        kind=kind,
                        src=src,
                        hid=hid,
                        qid=qid,
                        cutoffs=cutoffs,
                    )
                    all_events.extend(audit_events)
                    collected_for_job += len(audit_events)

            if (
                collected_for_job == 0
                and kind == "history_build"
                and add_metrics_doc.get("observations")
            ):
                all_events.extend(
                    _telemetry_events_from_sut_observations(
                        add_metrics_doc["observations"],
                        phase="history_build",
                        src=src,
                        hid=hid,
                    )
                )

            # Record failed/blocked query jobs without query-result artifact.
            # Never fabricate status="succeeded" when query-results is missing or corrupt.
            if kind == "query_eval" and qid and (folder / "outcome.json").is_file():
                out_doc = _safe_read_json(folder / "outcome.json")
                if isinstance(out_doc, Mapping):
                    raw_out_status = str(out_doc.get("status", status))
                    raw_out_error = str(out_doc.get("error", "")) or None
                    if raw_out_status == "succeeded":
                        eff_status = "failed"
                        eff_error = (
                            raw_out_error
                            or "missing_or_corrupt_query_result: outcome.json reported succeeded without valid query-results artifact"
                        )
                    else:
                        eff_status = raw_out_status
                        eff_error = raw_out_error
                    for k in cutoffs:
                        if (qid, k) not in outcomes_by_key:
                            outcomes_by_key[(qid, k)] = CutoffOutcome(
                                query_id=qid,
                                source_id=src,
                                history_id=hid,
                                top_k=k,
                                status=eff_status,
                                error=eff_error,
                            )

    histories = tuple(
        HistoryInfo(
            history_id=hid,
            source_id=str(doc["source_id"]),
            event_count=len(doc["history"]["events"]),
            build_seconds=history_build_seconds.get(hid),
            status=history_status.get(hid, "unknown"),
            turn_ack_ms=tuple(history_turn_ack_ms.get(hid, ())),
            turn_ready_ms=tuple(history_turn_ready_ms.get(hid, ())),
            deferred_build_wall_ms=history_deferred_wall_ms.get(hid),
            has_queued_state=bool(history_has_queued_state.get(hid, False)),
            write_granularity="turn",
            write_reused=bool(history_write_reused.get(hid, False)),
        )
        for hid, doc in sorted(history_docs.items())
    )

    if not started_dts and isinstance(launcher_doc.get("started_at"), str):
        parsed_start = _parse_iso_dt(launcher_doc["started_at"])
        if parsed_start:
            started_dts.append(parsed_start)
    if not ended_dts and isinstance(launcher_doc.get("finished_at"), str):
        parsed_end = _parse_iso_dt(launcher_doc["finished_at"])
        if parsed_end:
            ended_dts.append(parsed_end)

    started_iso = (
        min(started_dts).astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")
        if started_dts
        else None
    )
    finished_iso = (
        max(ended_dts).astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")
        if ended_dts
        else None
    )
    total_wall = (
        max(0.0, (max(ended_dts) - min(started_dts)).total_seconds())
        if started_dts and ended_dts
        else None
    )

    # Assemble subject & config_group metadata (supporting both local-mini8 and master native runs)
    spec_subject = (
        spec.get("subject") if isinstance(spec.get("subject"), Mapping) else {}
    )
    release_identity = (
        native_identity.get("release_identity")
        if isinstance(native_identity.get("release_identity"), Mapping)
        else {}
    )
    method_manifest = (
        native_identity.get("method_manifest")
        if isinstance(native_identity.get("method_manifest"), Mapping)
        else {}
    )
    manifest_memory = (
        method_manifest.get("memory")
        if isinstance(method_manifest.get("memory"), Mapping)
        else {}
    )
    manifest_protocol = (
        method_manifest.get("protocol")
        if isinstance(method_manifest.get("protocol"), Mapping)
        else {}
    )
    manifest_params = (
        manifest_protocol.get("parameters")
        if isinstance(manifest_protocol.get("parameters"), Mapping)
        else {}
    )
    sut_spec: Mapping[str, Any] = (
        observed_sut_spec
        if observed_sut_spec
        else (
            manifest_params.get("memory_sut")
            if isinstance(manifest_params.get("memory_sut"), Mapping)
            else {}
        )
    )
    inferred_arm = next(
        (arm for arm in observed_feature_arms if arm != "baseline"),
        observed_feature_arms[0] if observed_feature_arms else "",
    )
    inferred_sut_kind = str(
        sut_spec.get("kind") or manifest_memory.get("memory_id") or inferred_arm or ""
    ).strip()
    is_native_competitor = bool(
        not spec_subject
        and inferred_sut_kind
        and not _is_jiuwen_sut_name(inferred_sut_kind)
    )

    if is_native_competitor:
        sut_slug = inferred_sut_kind.lower()
        sut_display = _NATIVE_SUT_DISPLAY_NAMES.get(sut_slug) or str(
            sut_spec.get("name") or inferred_sut_kind
        )
        subject_meta = {
            "subject_id": sut_slug,
            "subject_name": sut_display,
            "subject_type": "competitor",
            "repository": str(sut_spec.get("repository") or ""),
            "commit": str(
                sut_spec.get("commit")
                or manifest_memory.get("version")
                or release_identity.get("sut_commit_sha")
                or ""
            ),
            "kit_commit": str(release_identity.get("kit_commit_sha") or ""),
        }
    else:
        subject_meta = {
            "subject_id": spec_subject.get("subject_id", "agent_memory"),
            "subject_name": spec_subject.get("subject_name", "Agent Memory"),
            "subject_type": spec_subject.get("subject_type", "agent_memory"),
            "repository": spec_subject.get(
                "repository", "https://gitcode.com/openJiuwen/agent-memory.git"
            ),
            "commit": spec_subject.get("commit")
            or spec.get("sut")
            or release_identity.get("sut_commit_sha")
            or manifest_memory.get("version")
            or "",
            "kit_commit": spec_subject.get("kit_commit")
            or spec.get("kit")
            or release_identity.get("kit_commit_sha")
            or "",
        }
        for extra_key in (
            "sut_repo",
            "ref",
            "sut_branch",
            "sut_mr",
            "is_custom_branch",
            "is_official_main",
        ):
            if extra_key in spec_subject and spec_subject[extra_key] not in (None, ""):
                subject_meta[extra_key] = spec_subject[extra_key]

    if spec_cg:
        config_group_meta = dict(spec_cg)
        if subject_meta["subject_type"] == "agent_memory":
            subject_meta["access_mode"] = (spec_cg.get("system_params") or {}).get("access_mode", "sdk")
            if subject_meta["access_mode"] == "mcp":
                tools, succeeded = set(), {}
                for attempt_root in attempts:
                    for audit in (attempt_root / "canonical-worker").glob("*/*/mcp-calls.jsonl"):
                        for row in _iter_jsonl(audit):
                            if row.get("method") == "initialize":
                                tools.update(row.get("tools", []))
                            elif row.get("success") is True:
                                name = row["method"]
                                succeeded[name] = succeeded.get(name, 0) + 1
                subject_meta["mcp_calls"] = {"available_tools": len(tools), "succeeded": dict(sorted(succeeded.items()))}
    else:
        inferred_cg_name = (
            spec.get("feature_arm")
            or inferred_arm
            or (
                f"{subject_meta['subject_id']}_native"
                if is_native_competitor
                else "baseline"
            )
        )
        config_group_meta = {
            "name": inferred_cg_name,
            "description": "",
            "method_fingerprint": identity.get("method_fingerprint")
            or selection_doc.get("method_fingerprint")
            or native_identity.get("method_fingerprint")
            or spec.get("method")
            or "",
            "deployment_id": identity.get("deployment_id")
            or selection_doc.get("deployment_id")
            or native_identity.get("runtime_deployment_id")
            or "",
            "cutoffs": list(cutoffs),
            "primary_cutoff": primary_cutoff,
            "workers": spec.get("workers"),
            "llm": {
                "model": cache_dep.get("model", ""),
                "endpoint": cache_dep.get("endpoint", ""),
                "max_tokens": cache_dep.get("max_tokens"),
                "thinking_enabled": cache_dep.get("thinking") != "disabled",
            },
            "embedding": {
                "model": "bge-m3:567m",
                "dimensions": 1024,
                "digest": cache_dep.get("embedding_digest", ""),
            },
            "system_params": {
                "infer": spec.get("infer", True),
                "classifier": spec.get("classifier", "llm"),
                "feature_arm": inferred_cg_name,
            },
            "cache_policy": {
                "llm_cache_mode": "read-write",
                "embedding_cache_mode": "read-write",
                "cache_dir": cache_dep.get("cache_dir", ""),
            },
        }

    fallback_date = (
        min(started_dts).astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
        if started_dts
        else datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    )
    run_date = _normalize_run_date(spec.get("run_date"), fallback_date)
    selection_digest = str(
        manifest.get("selection_digest")
        or spec.get("selection", {}).get("selection_digest")
        or selection_doc.get("selection_digest")
        or ""
    )
    selection_key = str(
        manifest.get("selection_key")
        or spec.get("selection", {}).get("selection_key")
        or (f"canonical-{selection_digest[:12]}" if selection_digest else "")
    )
    run_status_doc = _safe_read_json(root / "run-status.json", {})
    if isinstance(run_status_doc, Mapping):
        if run_status_doc.get("completion_reason"):
            subject_meta = {
                **subject_meta,
                "completion_reason": str(run_status_doc["completion_reason"]),
            }
        if run_status_doc.get("time_limit_seconds") is not None:
            subject_meta = {
                **subject_meta,
                "time_limit_seconds": float(run_status_doc["time_limit_seconds"]),
            }

    return SubjectRunData(
        subject=subject_meta,
        config_group=config_group_meta,
        selection={
            "selection_key": selection_key,
            "selection_digest": selection_digest,
        },
        run_id=str(
            spec.get("run_id")
            or identity.get("run_id")
            or selection_doc.get("run_id")
            or launcher_doc.get("run_id")
            or root.name
        ),
        run_date=run_date,
        started_at=started_iso,
        finished_at=finished_iso,
        total_wall_seconds=total_wall,
        cutoffs=cutoffs,
        primary_cutoff=primary_cutoff,
        histories=histories,
        questions=questions,
        outcomes=tuple(outcomes_by_key.values()),
        events=tuple(all_events),
        history_build_indexes=history_build_indexes,
    )


def collect_competitor_run(
    run_dir: str | Path,
    *,
    frozen_dir: str | Path | None = None,
    run_spec_override: Mapping[str, Any] | None = None,
) -> SubjectRunData:
    """Collect canonical metrics and per-question telemetry from a Competitor run directory."""
    root = Path(run_dir).resolve()
    spec = dict(run_spec_override or {})
    if not spec and (root / "run-spec.json").is_file():
        loaded_spec = _safe_read_json(root / "run-spec.json", {})
        if isinstance(loaded_spec, Mapping):
            spec = dict(loaded_spec)
    raw_identity = _safe_read_json(root / "identity.json", {})
    identity = raw_identity if isinstance(raw_identity, Mapping) else {}

    # Locate canonical fixtures (either inside run_dir/artifacts/canonical or frozen_dir)
    if (root / "artifacts" / "canonical" / "histories").is_dir():
        canonical_dir = root / "artifacts" / "canonical"
    elif frozen_dir is not None:
        canonical_dir = Path(frozen_dir).resolve() / "artifacts" / "canonical"
    elif spec.get("frozen_dir"):
        canonical_dir = (
            Path(str(spec["frozen_dir"])).resolve() / "artifacts" / "canonical"
        )
    else:
        raise FileNotFoundError(
            f"Cannot locate canonical fixtures for competitor run {root}; pass --frozen-dir"
        )

    history_docs, query_docs = _load_canonical_fixtures(canonical_dir)
    questions = _questions_from_docs(query_docs, history_docs)
    source_by_history = {
        hid: str(doc["source_id"]) for hid, doc in history_docs.items()
    }

    # History build durations
    history_build_seconds: dict[str, float] = {}
    history_status: dict[str, str] = {}
    history_turn_ack_ms: dict[str, list[float]] = defaultdict(list)
    history_write_granularity: dict[str, str] = {}
    for path in sorted(root.glob("history-*.json")):
        item = _safe_read_json(path)
        if not isinstance(item, Mapping) or "history" not in item:
            continue
        hid = str(item["history"])
        history_status[hid] = str(item.get("status", "unknown"))
        if isinstance(item.get("wall_ms"), (int, float)):
            history_build_seconds[hid] = float(item["wall_ms"]) / 1000.0
        elif isinstance(item.get("seconds"), (int, float)):
            history_build_seconds[hid] = float(item["seconds"])
        raw_batches = item.get("batches")
        if isinstance(raw_batches, list) and raw_batches:
            history_write_granularity[hid] = "batch"
            for b in raw_batches:
                if not isinstance(b, Mapping):
                    continue
                b_size = int(b.get("size") or 0)
                b_ms = b.get("wall_ms")
                if b_size > 0 and is_finite_number(b_ms) and float(b_ms) >= 0.0:
                    unit_ms = float(b_ms) / b_size
                    history_turn_ack_ms[hid].extend([unit_ms] * b_size)

    # Retrieval durations & hits
    retrieval_seconds: dict[str, float] = {}
    evidence_hits_by_qid: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(root.glob("evidence-*.json")):
        item = _safe_read_json(path)
        if not isinstance(item, Mapping) or "query" not in item:
            continue
        qid = str(item["query"])
        if isinstance(item.get("wall_ms"), (int, float)):
            retrieval_seconds[qid] = float(item["wall_ms"]) / 1000.0
        elif isinstance(item.get("seconds"), (int, float)):
            retrieval_seconds[qid] = float(item["seconds"])
        hits = item.get("hits")
        if isinstance(hits, list):
            evidence_hits_by_qid[qid] = hits

    spec_cg = (
        spec.get("config_group")
        if isinstance(spec.get("config_group"), Mapping)
        else {}
    )
    raw_cutoffs = spec_cg.get("cutoffs") or identity.get("cutoffs")
    observed_cutoffs: set[int] = set()
    outcomes_by_key: dict[tuple[str, int], CutoffOutcome] = {}
    all_events: list[TelemetryEvent] = []

    # Embedding / retrieval cache-events at root
    if (root / "cache-events.jsonl").is_file():
        for row in _iter_jsonl(root / "cache-events.jsonl"):
            stage = str(row.get("stage", "embedding"))
            phase = str(
                row.get("phase")
                or ("history_build" if not row.get("query_id") else "retrieval")
            )
            hid = row.get("history_id") or row.get("history")
            qid = row.get("query_id") or row.get("query")
            src = str(
                row.get("source_id")
                or row.get("source")
                or (source_by_history.get(str(hid), "") if hid else "")
            )
            all_events.append(
                TelemetryEvent(
                    stage=stage,
                    phase=phase,
                    source_id=src,
                    history_id=str(hid) if hid else None,
                    query_id=str(qid) if qid else None,
                    top_k=int(row["top_k"]) if row.get("top_k") is not None else None,
                    raw=row,
                )
            )
    elif (root / "embedding.jsonl").is_file():
        # Legacy competitor embedding meter log (uncached)
        for row in _iter_jsonl(root / "embedding.jsonl"):
            phase = "history_build" if row.get("stage") == "ingest" else "retrieval"
            texts = int(row.get("texts", 0) or 0)
            adapted = {
                "stage": "embedding",
                "phase": phase,
                "upstream": 1,
                "lookups": 0,
                "hits": 0,
                "misses": 0,
                "bypass": texts,
                "input_items": texts,
                "upstream_items": texts,
                "usage": row.get("usage") or {},
                "status": row.get("status", 200),
            }
            all_events.append(
                TelemetryEvent(
                    stage="embedding",
                    phase=phase,
                    source_id=str(row.get("source", "")),
                    history_id=str(row["history"]) if row.get("history") else None,
                    query_id=str(row["query"]) if row.get("query") else None,
                    top_k=None,
                    raw=adapted,
                )
            )

    # Per-(query, cutoff) score results & LLM cache-events
    questions_by_slug = {
        hashlib.sha256(q.query_id.encode("utf-8")).hexdigest()[:24]: q
        for q in questions
    }
    for result_path in sorted(root.glob("scores/*/*/result.json")):
        try:
            row = _read_json(result_path)
            if not isinstance(row, Mapping):
                raise ValueError("competitor score result is not a JSON object")
            qid = str(row["query"])
            hid = str(row["history"])
            src = str(row["source"])
            k = int(row["depth"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            q_slug = result_path.parent.parent.name
            matched_q = questions_by_slug.get(q_slug)
            try:
                inferred_k = int(result_path.parent.name)
            except ValueError:
                inferred_k = None
            if matched_q is not None and inferred_k is not None:
                observed_cutoffs.add(inferred_k)
                outcomes_by_key[(matched_q.query_id, inferred_k)] = CutoffOutcome(
                    query_id=matched_q.query_id,
                    source_id=matched_q.source_id,
                    history_id=matched_q.history_id,
                    top_k=inferred_k,
                    status="failed",
                    error=f"corrupt_artifact: {result_path.name}: {type(exc).__name__}",
                )
            continue
        observed_cutoffs.add(k)
        judge = row.get("judge") or {}
        ans_sec = (
            float(row["answer_latency_ms"]) / 1000.0
            if isinstance(row.get("answer_latency_ms"), (int, float))
            else None
        )
        jdg_sec = (
            float(row["judge_latency_ms"]) / 1000.0
            if isinstance(row.get("judge_latency_ms"), (int, float))
            else None
        )
        ret_sec = (
            float(row["retrieval_latency_ms"]) / 1000.0
            if isinstance(row.get("retrieval_latency_ms"), (int, float))
            else retrieval_seconds.get(qid)
        )
        full_hits = evidence_hits_by_qid.get(qid)
        if full_hits:
            comp_ctxs = normalize_competitor_contexts(
                full_hits,
                top_k=k,
                sanitize=_redact_public_text,
                keep_full_content=True,
            )
        else:
            raw_comp_ctxs = row.get("retrieved_contexts")
            if isinstance(raw_comp_ctxs, list) and raw_comp_ctxs:
                comp_ctxs = normalize_competitor_contexts(
                    raw_comp_ctxs,
                    top_k=k,
                    sanitize=_redact_public_text,
                    keep_full_content=True,
                )
            else:
                comp_ctxs = ()
        outcomes_by_key[(qid, k)] = CutoffOutcome(
            query_id=qid,
            source_id=src,
            history_id=hid,
            top_k=k,
            status=str(row.get("status", "unknown")),
            metric_name=str(judge.get("primary_metric_name", ""))
            if isinstance(judge, Mapping)
            else "",
            score=(
                float(judge["primary_metric_value"])
                if isinstance(judge, Mapping)
                and judge.get("primary_metric_value") is not None
                else None
            ),
            passed=judge.get("passed") if isinstance(judge, Mapping) else None,
            actual_k=int(row["actual_k"]) if row.get("actual_k") is not None else None,
            model_answer=str(row.get("answer", "")),
            judge_rationale=str(judge.get("rationale", ""))
            if isinstance(judge, Mapping)
            else "",
            error=str(row["error"]) if row.get("error") else None,
            retrieval_seconds=ret_sec,
            answer_seconds=ans_sec,
            judge_seconds=jdg_sec,
            retrieved_contexts=comp_ctxs,
        )
        ledger = result_path.with_name("cache-events.jsonl")
        for ev in _iter_jsonl(ledger):
            stage = str(ev.get("stage", ""))
            phase = (
                stage
                if stage in ("answer", "judge")
                else str(ev.get("phase") or STAGE_TO_PHASE.get(stage, "answer"))
            )
            all_events.append(
                TelemetryEvent(
                    stage=stage,
                    phase=phase,
                    source_id=src,
                    history_id=hid,
                    query_id=qid,
                    top_k=k,
                    raw=ev,
                )
            )

    cutoffs = tuple(sorted(int(c) for c in (raw_cutoffs or observed_cutoffs or (50,))))
    primary_cutoff = int(
        spec_cg.get("primary_cutoff") or (50 if 50 in cutoffs else cutoffs[-1])
    )

    histories = tuple(
        HistoryInfo(
            history_id=hid,
            source_id=str(doc["source_id"]),
            event_count=len(doc["history"]["events"]),
            build_seconds=history_build_seconds.get(hid),
            status=history_status.get(hid, "unknown"),
            turn_ack_ms=tuple(history_turn_ack_ms.get(hid, ())),
            write_granularity=history_write_granularity.get(hid, "batch"),
        )
        for hid, doc in sorted(history_docs.items())
    )

    spec_subject = (
        spec.get("subject") if isinstance(spec.get("subject"), Mapping) else {}
    )
    system_name = str(
        spec_subject.get("subject_name") or identity.get("system") or root.name
    )
    subject_meta = {
        "subject_id": spec_subject.get("subject_id") or system_name.lower(),
        "subject_name": system_name,
        "subject_type": "competitor",
        "repository": spec_subject.get("repository", ""),
        "commit": spec_subject.get("commit") or identity.get("commit") or "",
        "kit_commit": spec_subject.get("kit_commit", ""),
    }

    if spec_cg:
        config_group_meta = dict(spec_cg)
    else:
        config_group_meta = {
            "name": f"{system_name.lower()}_default",
            "description": "",
            "method_fingerprint": "",
            "deployment_id": "",
            "cutoffs": list(cutoffs),
            "primary_cutoff": primary_cutoff,
            "workers": 1,
            "llm": {},
            "embedding": {
                "model": identity.get("embedding", ""),
                "dimensions": 1024,
                "digest": identity.get("digest", ""),
            },
            "system_params": {},
            "cache_policy": {},
        }

    # Estimate total wall seconds from history + retrieval + score durations if timing metadata absent
    raw_timing = _safe_read_json(root / "timing.json", {})
    timing = raw_timing if isinstance(raw_timing, Mapping) else {}
    started_at = timing.get("started_at")
    finished_at = timing.get("finished_at")
    total_wall = timing.get("total_wall_seconds")
    if total_wall is None:
        parts = [v for v in history_build_seconds.values() if v is not None]
        parts += [v for v in retrieval_seconds.values() if v is not None]
        parts += [
            (o.answer_seconds or 0.0) + (o.judge_seconds or 0.0)
            for o in outcomes_by_key.values()
        ]
        total_wall = sum(parts) if parts else None

    run_date = _normalize_run_date(
        spec.get("run_date"), datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    )
    run_status_doc = _safe_read_json(root / "run-status.json", {})
    if isinstance(run_status_doc, Mapping):
        if run_status_doc.get("completion_reason"):
            subject_meta = {
                **subject_meta,
                "completion_reason": str(run_status_doc["completion_reason"]),
            }
        if run_status_doc.get("time_limit_seconds") is not None:
            subject_meta = {
                **subject_meta,
                "time_limit_seconds": float(run_status_doc["time_limit_seconds"]),
            }

    return SubjectRunData(
        subject=subject_meta,
        config_group=config_group_meta,
        selection={
            "selection_key": spec.get("selection", {}).get("selection_key", ""),
            "selection_digest": identity.get("selection")
            or spec.get("selection", {}).get("selection_digest", ""),
        },
        run_id=str(
            spec.get("run_id") or f"competitor-{system_name.lower()}-{run_date}"
        ),
        run_date=run_date,
        started_at=started_at,
        finished_at=finished_at,
        total_wall_seconds=total_wall,
        cutoffs=cutoffs,
        primary_cutoff=primary_cutoff,
        histories=histories,
        questions=questions,
        outcomes=tuple(outcomes_by_key.values()),
        events=tuple(all_events),
    )


def _is_canonical_run_dir(run_dir: Path) -> bool:
    canonical = run_dir / "artifacts" / "canonical"
    if (canonical / "query-results").is_dir():
        return True
    return (
        (canonical / "selection.json").is_file()
        and (canonical / "histories").is_dir()
        and not (run_dir / "scores").is_dir()
    )


def detect_subject_type(run_dir: Path) -> str:
    spec_path = run_dir / "run-spec.json"
    if spec_path.is_file():
        spec = _safe_read_json(spec_path, {})
        subj = spec.get("subject") if isinstance(spec, Mapping) else None
        if isinstance(subj, Mapping) and subj.get("subject_type") in {
            "agent_memory",
            "competitor",
        }:
            return str(subj["subject_type"])
    if _is_canonical_run_dir(run_dir):
        native_id = _load_master_native_identity(run_dir)
        mm = (
            native_id.get("method_manifest")
            if isinstance(native_id.get("method_manifest"), Mapping)
            else {}
        )
        mem_id = str(
            (mm.get("memory") or {}).get("memory_id", "")
            if isinstance(mm.get("memory"), Mapping)
            else ""
        ).strip()
        if mem_id and not _is_jiuwen_sut_name(mem_id):
            return "competitor"
        hb_dir = run_dir / "artifacts" / "canonical" / "history-builds"
        if hb_dir.is_dir():
            for hb_path in sorted(hb_dir.glob("*.json")):
                try:
                    hb_doc = _read_json(hb_path)
                    sut_kind = str(
                        (hb_doc.get("sut_spec") or {}).get("kind", "")
                        if isinstance(hb_doc.get("sut_spec"), Mapping)
                        else ""
                    ).strip()
                    if sut_kind and not _is_jiuwen_sut_name(sut_kind):
                        return "competitor"
                except (OSError, ValueError, TypeError):
                    continue
        return "agent_memory"
    if (run_dir / "identity.json").is_file() or (run_dir / "scores").is_dir():
        return "competitor"
    return "agent_memory"


def generate_report_for_run(
    run_dir: str | Path,
    *,
    include: Sequence[str | Path] = (),
    frozen_dir: str | Path | None = None,
    subject_type: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Collect run artifacts, build fixed-format report, and atomically write JSON/MD/HTML."""
    root = Path(run_dir).resolve()
    is_canonical = _is_canonical_run_dir(root)
    has_legacy_scores = (root / "scores").is_dir()
    kind = subject_type or detect_subject_type(root)
    if is_canonical and not has_legacy_scores:
        data = collect_agent_memory_run(root, include=include)
    elif kind == "competitor":
        data = collect_competitor_run(root, frozen_dir=frozen_dir)
    else:
        data = collect_agent_memory_run(root, include=include)
    report = build_daily_report(data)
    paths = write_daily_report(report, root)
    return report, paths


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the fixed-format single-subject daily evaluation report (JSON/MD/HTML)."
    )
    parser.add_argument(
        "run_dir",
        type=Path,
        help="Run directory for one subject under one config group.",
    )
    parser.add_argument(
        "--include",
        action="append",
        type=Path,
        default=[],
        help="Additional recovery attempt directory (Agent Memory).",
    )
    parser.add_argument(
        "--frozen-dir",
        type=Path,
        default=None,
        help="Directory containing artifacts/canonical fixtures (for competitor runs).",
    )
    parser.add_argument(
        "--subject-type", choices=("agent_memory", "competitor"), default=None
    )
    args = parser.parse_args(argv)
    report, paths = generate_report_for_run(
        args.run_dir,
        include=args.include,
        frozen_dir=args.frozen_dir,
        subject_type=args.subject_type,
    )
    acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
    print(
        json.dumps(
            {
                "subject": report["1_test_subject"]["subject_name"],
                "config_group": report["2_config_group"]["config_group"],
                "overall_mean_score_percent": acc["overall_mean_score_percent"],
                "binary_accuracy_percent": acc["binary_accuracy_percent"],
                "llm_cache_hit_rate_percent": report["6_cache_hit_rate_stats"][
                    "llm_cache"
                ]["hit_rate_percent"],
                "embedding_cache_hit_rate_percent": report["6_cache_hit_rate_stats"][
                    "embedding_cache"
                ]["item_hit_rate_percent"],
                "paths": paths,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
