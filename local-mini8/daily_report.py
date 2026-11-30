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

DAILY_REPORT_SCHEMA_VERSION = 1
DAILY_REPORT_KIND = "daily_subject_evaluation_report"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

DATASET_LABELS = {
    "beam": "BEAM",
    "locomo_refined": "LoCoMo Refined",
    "longmemeval": "LongMemEval",
    "personamem": "PersonaMem",
}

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
)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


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
    if value is None:
        return None
    return round(float(value), digits)


def _percentile_summary(values: Sequence[float]) -> dict[str, float | int | None]:
    ordered = sorted(float(v) for v in values if v is not None)
    if not ordered:
        return {
            "count": 0,
            "total": 0.0,
            "mean": None,
            "p50": None,
            "p90": None,
            "max": None,
        }

    def _pct(p: int) -> float:
        idx = (len(ordered) - 1) * p / 100.0
        lo = math.floor(idx)
        hi = math.ceil(idx)
        return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)

    return {
        "count": len(ordered),
        "total": round(sum(ordered), 4),
        "mean": round(sum(ordered) / len(ordered), 4),
        "p50": round(_pct(50), 4),
        "p90": round(_pct(90), 4),
        "max": round(ordered[-1], 4),
    }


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


@dataclass(frozen=True)
class QuestionInfo:
    query_id: str
    source_id: str
    history_id: str
    canonical_family: str = ""
    raw_family: str = ""
    question: str = ""
    reference_answers: tuple[str, ...] = ()
    rubric_items: tuple[str, ...] = ()
    options: tuple[str, ...] = ()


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
    other_incomplete = len(outcomes) - len(succeeded) - len(failed) - len(blocked)

    scored_values = [float(o.score) for o in succeeded if o.score is not None]
    binary = [o for o in succeeded if o.passed is not None]
    binary_correct = sum(1 for o in binary if o.passed)
    continuous = [o for o in succeeded if o.passed is None and o.score is not None]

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
        valid = [r for r in rows if r.status == "succeeded" and r.score is not None]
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
        "incomplete_questions": max(0, planned_count - len(succeeded))
        + max(0, other_incomplete - max(0, planned_count - len(outcomes))),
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
                    "question": _redact_public_text(q.question),
                    "reference_answers": [
                        _redact_public_text(a) for a in q.reference_answers
                    ],
                    "rubric_items": [_redact_public_text(r) for r in q.rubric_items],
                    "model_answer": _redact_public_text(o.model_answer),
                    "judge_rationale": _redact_public_text(o.judge_rationale),
                    "error": _redact_public_text(o.error) if o.error else None,
                }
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
        elif phase == "retrieval" and ev.query_id:
            _accumulate_event_into_token_bucket(
                query_retrieval_tokens.setdefault(ev.query_id, _empty_token_bucket()),
                raw,
            )
            if isinstance(raw.get("wall_ms"), (int, float)):
                query_cutoff_stage_wall_ms[(ev.query_id, None, "retrieval")] += float(
                    raw["wall_ms"]
                )
        elif phase in ("answer", "judge") and ev.query_id:
            _accumulate_event_into_token_bucket(
                query_cutoff_stage_tokens[(ev.query_id, ev.top_k, phase)], raw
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
        "judge": [],
        "query_total": [],
    }
    for h in sorted(data.histories, key=lambda item: (item.source_id, item.history_id)):
        if h.build_seconds is not None:
            stage_duration_samples["history_build"].append(float(h.build_seconds))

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
                "embedding_tokens": round(h_tok["embedding_tokens"] / hist_div, 2),
            }
            r_alloc = {
                "prompt_tokens": round(r_tok["prompt_tokens"] / num_cutoffs, 2),
                "completion_tokens": round(r_tok["completion_tokens"] / num_cutoffs, 2),
                "total_tokens": round(r_tok["total_tokens"] / num_cutoffs, 2),
                "embedding_tokens": round(r_tok["embedding_tokens"] / num_cutoffs, 2),
            }
            query_llm_total = round(
                r_alloc["total_tokens"] + a_tok["total_tokens"] + j_tok["total_tokens"],
                2,
            )
            allocated_llm_total = round(h_alloc["total_tokens"] + query_llm_total, 2)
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
                            "embedding_tokens": h_tok["embedding_tokens"],
                        },
                        "history_build_allocated": h_alloc,
                        "retrieval": {
                            "prompt_tokens": r_alloc["prompt_tokens"],
                            "completion_tokens": r_alloc["completion_tokens"],
                            "total_tokens": r_alloc["total_tokens"],
                            "embedding_tokens": r_alloc["embedding_tokens"],
                        },
                        "answer": {
                            "prompt_tokens": a_tok["prompt_tokens"],
                            "completion_tokens": a_tok["completion_tokens"],
                            "total_tokens": a_tok["total_tokens"],
                        },
                        "judge": {
                            "prompt_tokens": j_tok["prompt_tokens"],
                            "completion_tokens": j_tok["completion_tokens"],
                            "total_tokens": j_tok["total_tokens"],
                        },
                    },
                    "query_llm_total_tokens": query_llm_total,
                    "allocated_llm_total_tokens": allocated_llm_total,
                    "allocated_embedding_tokens": allocated_embed_total,
                }
            )

            # Per-question stage durations
            ret_sec = o.retrieval_seconds if o is not None else None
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

            h_sec_alloc = (h_sec_raw / hist_div) if h_sec_raw is not None else None
            known_query_parts = [
                v for v in (ret_sec, ans_sec, jdg_sec) if v is not None
            ]
            query_total_sec = sum(known_query_parts) if known_query_parts else None
            alloc_parts = [v for v in (h_sec_alloc, query_total_sec) if v is not None]
            alloc_total_sec = sum(alloc_parts) if alloc_parts else None

            if k == primary_cutoff:
                if ret_sec is not None:
                    stage_duration_samples["retrieval"].append(float(ret_sec))
                if ans_sec is not None:
                    stage_duration_samples["answer"].append(float(ans_sec))
                if jdg_sec is not None:
                    stage_duration_samples["judge"].append(float(jdg_sec))
                if query_total_sec is not None:
                    stage_duration_samples["query_total"].append(float(query_total_sec))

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

    report: dict[str, Any] = {
        "schema_version": DAILY_REPORT_SCHEMA_VERSION,
        "report_kind": DAILY_REPORT_KIND,
        "generated_at": now_iso,
        "1_test_subject": {
            "subject_id": str(data.subject.get("subject_id", "unknown")),
            "subject_name": str(data.subject.get("subject_name", "Unknown")),
            "subject_type": str(data.subject.get("subject_type", "agent_memory")),
            "repository": str(data.subject.get("repository", "")),
            "commit": str(data.subject.get("commit", "")),
            "kit_commit": str(data.subject.get("kit_commit", "")),
            "run_id": data.run_id,
            "run_date": data.run_date,
            "started_at": data.started_at,
            "finished_at": data.finished_at,
            "total_wall_seconds": _round_opt(data.total_wall_seconds, 3),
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
            "embedding": dict(data.config_group.get("embedding") or {}),
            "system_params": dict(data.config_group.get("system_params") or {}),
            "cache_policy": dict(data.config_group.get("cache_policy") or {}),
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": primary_cutoff,
            "overall_accuracy": overall_accuracy,
            "questions": question_result_rows,
        },
        "4_question_token_usage_by_stage": {
            "accounting_note": (
                "history_build 为所属历史建库实际消耗；同一历史被 N 道题共享时，同时给出原始值(raw)"
                "与均摊值(allocated = raw / (N × 档位数))，所有行 allocated 之和等于本次运行真实总消耗。"
                "缓存命中请求的上游消耗记为 0，逻辑消耗另记于 logical_*。"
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
                "history_build 为所属历史建库耗时；多题共享历史时同时给出原始耗时(raw)与按题均摊耗时(allocated)。"
                "单题查询总耗时 query_total = retrieval + answer + judge。"
            ),
            "summary": {
                "run_wall_seconds": _round_opt(data.total_wall_seconds, 3),
                "by_stage_seconds": {
                    name: _percentile_summary(values)
                    for name, values in stage_duration_samples.items()
                },
            },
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
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.{digits}f}"
    return str(value)


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.2f}%"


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
        f"# 每日记忆评测报告 — {s1['subject_name']} ({s2['config_group']})",
        "",
        f"> 生成时间：{report['generated_at']} | 报告版本：v{report['schema_version']} | 内容摘要：`{report['report_content_sha256'][:16]}`",
        "",
        "## 1. 测试对象",
        "",
    ]
    lines.extend(
        _md_table(
            ["字段", "值"],
            [
                ["测试对象名称", s1["subject_name"]],
                ["对象标识 (subject_id)", f"`{s1['subject_id']}`"],
                [
                    "对象类型",
                    "Agent Memory（自研）"
                    if s1["subject_type"] == "agent_memory"
                    else "竞品（Competitor）",
                ],
                ["代码仓库", s1["repository"] or "—"],
                ["被测提交 (commit)", f"`{s1['commit']}`" if s1["commit"] else "—"],
                [
                    "评测工具提交 (kit_commit)",
                    f"`{s1['kit_commit']}`" if s1["kit_commit"] else "—",
                ],
                ["运行 ID (run_id)", f"`{s1['run_id']}`"],
                ["测试日期", s1["run_date"]],
                [
                    "开始 / 结束时间",
                    f"{s1['started_at'] or '—'} / {s1['finished_at'] or '—'}",
                ],
                ["整轮墙钟耗时（秒）", _fmt_num(s1["total_wall_seconds"], digits=2)],
                [
                    "评测样本集",
                    f"selection=`{sel['selection_key'] or '—'}`，{sel['dataset_count']} 个数据集（{', '.join(sel['datasets'])}），"
                    f"{sel['history_count']} 份历史（{_fmt_num(sel['event_count'])} 条事件），{sel['question_count']} 道题",
                ],
            ],
        )
    )

    lines.extend(["", "## 2. 配置组", ""])
    sys_params_str = json.dumps(
        s2.get("system_params") or {}, ensure_ascii=False, sort_keys=True
    )
    lines.extend(
        _md_table(
            ["配置项", "值"],
            [
                ["配置组名称", f"`{s2['config_group']}`"],
                ["配置说明", s2["description"] or "—"],
                [
                    "检索深度档位 (cutoffs)",
                    ", ".join(f"Top {k}" for k in s2["cutoffs"])
                    + f"（主档 Top {s2['primary_cutoff']}）",
                ],
                ["并发度 (workers)", _fmt_num(s2.get("workers"))],
                [
                    "LLM 模型 / 端点",
                    f"`{llm_cfg.get('model', '—')}` @ `{llm_cfg.get('endpoint', '—')}`",
                ],
                [
                    "LLM 参数",
                    f"max_tokens={_fmt_num(llm_cfg.get('max_tokens'))}, "
                    f"thinking={_fmt_num(llm_cfg.get('thinking_enabled'))}, "
                    f"temperature={_fmt_num(llm_cfg.get('temperature'))}",
                ],
                [
                    "Embedding 模型 / 维度",
                    f"`{emb_cfg.get('model', '—')}` ({_fmt_num(emb_cfg.get('dimensions'))} 维, digest=`{str(emb_cfg.get('digest', ''))[:16] or '—'}`)",
                ],
                ["系统参数 (system_params)", f"`{sys_params_str}`"],
                [
                    "缓存策略",
                    f"LLM={cache_cfg.get('llm_cache_mode', '—')}, Embedding={cache_cfg.get('embedding_cache_mode', '—')}",
                ],
                [
                    "方法指纹 (method_fingerprint)",
                    f"`{s2['method_fingerprint'] or '—'}`",
                ],
            ],
        )
    )

    lines.extend(
        ["", f"## 3. 每道题的结果与总正确率（主档 Top {s3['primary_cutoff']}）", ""]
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
                    "二元题正确率（对 / 总二元题）",
                    f"{acc['binary_correct']} / {acc['binary_total']} ({_fmt_pct(acc['binary_accuracy_percent'])})",
                ],
                [
                    "连续分题均分（如 BEAM）",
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
                    "成功 / 计划",
                    "综合均分（总正确率）",
                    "二元题正确率",
                    "连续分题均分",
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
    lines.extend(["", "### 按数据集原生指标汇总", ""])
    lines.extend(
        _md_table(
            ["数据集", "原生指标", "有效 / 计划", "二元通过", "均值"],
            [
                [
                    row["dataset_name"],
                    row["metric_name"] or "—",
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
    lines.extend(["", "### 每道题结果明细", ""])
    lines.extend(
        _md_table(
            [
                "#",
                "数据集",
                "题目 ID",
                "题型",
                "Top K",
                "状态",
                "指标",
                "得分",
                "结果",
                "实际召回",
                "错误",
            ],
            [
                [
                    row["index"],
                    row["dataset_name"],
                    f"`{row['query_id']}`",
                    row["canonical_family"] or row["raw_family"] or "—",
                    row["top_k"],
                    row["status"],
                    row["metric_name"] or "—",
                    _fmt_num(row["score"], digits=4),
                    row["result_label"],
                    _fmt_num(row["actual_k"]),
                    row["error"] or "—",
                ]
                for row in s3["questions"]
            ],
        )
    )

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
                "上游请求数",
                "输入 Token",
                "输出 Token",
                "LLM 总 Token（上游）",
                "LLM 逻辑 Token（含缓存）",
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
                    ("history_build", "history_build（灌历史）"),
                    ("retrieval", "retrieval（检索）"),
                    ("answer", "answer（作答）"),
                    ("judge", "judge（判分）"),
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
    lines.extend(["", "### 每道题分阶段 Token 明细", ""])
    lines.extend(
        _md_table(
            [
                "数据集",
                "题目 ID",
                "Top K",
                "共享历史题数",
                "灌历史(原始)",
                "灌历史(均摊)",
                "检索(LLM)",
                "作答(in/out/总)",
                "判分(in/out/总)",
                "单题查询 LLM",
                "单题均摊 LLM 总计",
                "均摊 Embedding",
            ],
            [
                [
                    row["dataset_name"],
                    f"`{row['query_id']}`",
                    row["top_k"],
                    row["history_shared_by"],
                    _fmt_num(row["stages"]["history_build_raw"]["total_tokens"]),
                    _fmt_num(row["stages"]["history_build_allocated"]["total_tokens"]),
                    _fmt_num(row["stages"]["retrieval"]["total_tokens"]),
                    f"{_fmt_num(row['stages']['answer']['prompt_tokens'])}/{_fmt_num(row['stages']['answer']['completion_tokens'])}/{_fmt_num(row['stages']['answer']['total_tokens'])}",
                    f"{_fmt_num(row['stages']['judge']['prompt_tokens'])}/{_fmt_num(row['stages']['judge']['completion_tokens'])}/{_fmt_num(row['stages']['judge']['total_tokens'])}",
                    _fmt_num(row["query_llm_total_tokens"]),
                    _fmt_num(row["allocated_llm_total_tokens"]),
                    _fmt_num(row["allocated_embedding_tokens"]),
                ]
                for row in s4["questions"]
            ],
        )
    )

    lines.extend(
        ["", "## 5. 每道题的执行时间（分阶段）", "", f"> {s5['accounting_note']}", ""]
    )
    dur_sum = s5["summary"]["by_stage_seconds"]
    lines.extend(["### 分阶段耗时统计（秒）", ""])
    lines.extend(
        _md_table(
            [
                "阶段",
                "样本数",
                "累计（秒）",
                "均值（秒）",
                "P50（秒）",
                "P90（秒）",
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
                    _fmt_num(dur_sum[key]["max"], digits=2),
                ]
                for key, label in (
                    ("history_build", "history_build（按历史）"),
                    ("retrieval", "retrieval（检索）"),
                    ("answer", "answer（作答）"),
                    ("judge", "judge（判分）"),
                    ("query_total", "query_total（单题查询总计）"),
                )
            ],
        )
    )
    lines.extend(["", "### 每道题分阶段耗时明细（秒）", ""])
    lines.extend(
        _md_table(
            [
                "数据集",
                "题目 ID",
                "Top K",
                "共享历史题数",
                "灌历史(原始)",
                "灌历史(均摊)",
                "检索",
                "作答",
                "判分",
                "单题查询总耗时",
                "均摊总耗时",
            ],
            [
                [
                    row["dataset_name"],
                    f"`{row['query_id']}`",
                    row["top_k"],
                    row["history_shared_by"],
                    _fmt_num(row["stages_seconds"]["history_build_raw"], digits=2),
                    _fmt_num(
                        row["stages_seconds"]["history_build_allocated"], digits=2
                    ),
                    _fmt_num(row["stages_seconds"]["retrieval"], digits=2),
                    _fmt_num(row["stages_seconds"]["answer"], digits=2),
                    _fmt_num(row["stages_seconds"]["judge"], digits=2),
                    _fmt_num(row["query_total_seconds"], digits=2),
                    _fmt_num(row["allocated_total_seconds"], digits=2),
                ]
                for row in s5["questions"]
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
                "查库数",
                "命中数",
                "未命中数",
                "绕过数",
                "命中率",
                "上游实发请求",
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
                    f"省 {_fmt_num(lc['saved_requests'])} 次请求 / {_fmt_num(lc['saved_tokens'])} token",
                ],
                [
                    "Embedding 向量缓存（按文本条数）",
                    _fmt_num(ec["item_lookups"]),
                    _fmt_num(ec["item_hits"]),
                    _fmt_num(ec["item_misses"]),
                    _fmt_num(ec["item_bypass"]),
                    _fmt_pct(ec["item_hit_rate_percent"]),
                    f"{_fmt_num(ec['upstream_requests'])} 批 / {_fmt_num(ec['upstream_items'])} 条",
                    f"省 {_fmt_num(ec['saved_items'])} 条文本向量化",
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
                "查库数",
                "命中数",
                "未命中",
                "绕过",
                "命中率",
                "上游实发",
                "节省 Token",
            ],
            [
                [
                    stage,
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
                "LLM 命中 / 查库",
                "LLM 命中率",
                "Embedding 命中 / 查库（条）",
                "Embedding 命中率",
            ],
            [
                [
                    phase,
                    f"{_fmt_num(lc['by_phase'][phase]['hits'])} / {_fmt_num(lc['by_phase'][phase]['lookups'])}",
                    _fmt_pct(lc["by_phase"][phase]["hit_rate_percent"]),
                    f"{_fmt_num(ec['by_phase'][phase]['item_hits'])} / {_fmt_num(ec['by_phase'][phase]['item_lookups'])}",
                    _fmt_pct(ec["by_phase"][phase]["item_hit_rate_percent"]),
                ]
                for phase in ("history_build", "query_eval")
            ],
        )
    )
    lines.append("")
    return "\n".join(lines)


def _html_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in row) + "</tr>"
        for row in rows
    )
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def render_daily_report_html(report: Mapping[str, Any]) -> str:
    """Render the fixed 6-section self-contained HTML daily report."""
    s1 = report["1_test_subject"]
    s2 = report["2_config_group"]
    s3 = report["3_question_results_and_accuracy"]
    s4 = report["4_question_token_usage_by_stage"]
    s5 = report["5_question_duration_by_stage"]
    s6 = report["6_cache_hit_rate_stats"]
    acc = s3["overall_accuracy"]
    tot = s4["totals_by_stage"]
    lc = s6["llm_cache"]
    ec = s6["embedding_cache"]
    sel = s1["selection"]
    llm_cfg = s2.get("llm") or {}
    emb_cfg = s2.get("embedding") or {}
    cache_cfg = s2.get("cache_policy") or {}

    cards = [
        (
            "测试对象",
            s1["subject_name"],
            "Agent Memory" if s1["subject_type"] == "agent_memory" else "竞品",
        ),
        ("配置组", s2["config_group"], f"主档 Top {s2['primary_cutoff']}"),
        (
            "总正确率（均分）",
            _fmt_pct(acc["overall_mean_score_percent"]),
            f"二元 {acc['binary_correct']}/{acc['binary_total']} · 完成 {acc['succeeded_questions']}/{acc['planned_questions']}",
        ),
        (
            "LLM 总 Token（上游）",
            _fmt_num(tot["all_llm"]["total_tokens"]),
            f"Embedding {_fmt_num(tot['all_embedding']['total_tokens'])}",
        ),
        (
            "整轮耗时",
            f"{_fmt_num(s1['total_wall_seconds'], digits=2)} s",
            f"查询均值 {_fmt_num(s5['summary']['by_stage_seconds']['query_total']['mean'], digits=2)} s",
        ),
        (
            "缓存命中率",
            f"LLM {_fmt_pct(lc['hit_rate_percent'])}",
            f"Embed {_fmt_pct(ec['item_hit_rate_percent'])}",
        ),
    ]
    cards_html = (
        '<div class="cards">'
        + "".join(
            f'<div class="card"><div class="label">{escape(label)}</div>'
            f'<div class="val">{escape(str(val))}</div>'
            f'<div class="sub">{escape(str(sub))}</div></div>'
            for label, val, sub in cards
        )
        + "</div>"
    )

    sec1 = _html_table(
        ["字段", "值"],
        [
            ["测试对象", f"{s1['subject_name']} ({s1['subject_id']})"],
            [
                "对象类型",
                "Agent Memory（自研）"
                if s1["subject_type"] == "agent_memory"
                else "竞品（Competitor）",
            ],
            ["代码仓库", s1["repository"] or "—"],
            [
                "被测提交 / 评测工具提交",
                f"{s1['commit'] or '—'} / {s1['kit_commit'] or '—'}",
            ],
            ["运行 ID / 日期", f"{s1['run_id']} ({s1['run_date']})"],
            ["开始 / 结束", f"{s1['started_at'] or '—'} / {s1['finished_at'] or '—'}"],
            [
                "样本集",
                f"{sel['selection_key'] or '—'} · {sel['dataset_count']} 数据集 · {sel['history_count']} 历史 ({_fmt_num(sel['event_count'])} 事件) · {sel['question_count']} 题",
            ],
        ],
    )
    sec2 = _html_table(
        ["配置项", "值"],
        [
            ["配置组", f"{s2['config_group']} — {s2['description'] or '—'}"],
            [
                "检索深度",
                ", ".join(f"Top {k}" for k in s2["cutoffs"])
                + f"（主档 Top {s2['primary_cutoff']}）",
            ],
            [
                "LLM",
                f"{llm_cfg.get('model', '—')} @ {llm_cfg.get('endpoint', '—')} | max_tokens={_fmt_num(llm_cfg.get('max_tokens'))} | thinking={_fmt_num(llm_cfg.get('thinking_enabled'))}",
            ],
            [
                "Embedding",
                f"{emb_cfg.get('model', '—')} ({_fmt_num(emb_cfg.get('dimensions'))}d) | digest={str(emb_cfg.get('digest', ''))[:16] or '—'}",
            ],
            [
                "系统参数",
                json.dumps(
                    s2.get("system_params") or {}, ensure_ascii=False, sort_keys=True
                ),
            ],
            [
                "缓存策略",
                f"LLM={cache_cfg.get('llm_cache_mode', '—')} | Embedding={cache_cfg.get('embedding_cache_mode', '—')}",
            ],
            ["方法指纹", s2["method_fingerprint"] or "—"],
        ],
    )
    sec3_ds = _html_table(
        ["数据集", "原生指标", "有效 / 计划", "二元通过", "均值"],
        [
            [
                row["dataset_name"],
                row["metric_name"] or "—",
                f"{row['succeeded_questions']}/{row['planned_questions']}",
                f"{row['binary_correct']}/{row['binary_total']}"
                if row["binary_total"]
                else "—",
                _fmt_num(row["mean_score"], digits=4),
            ]
            for row in acc["by_dataset"]
        ],
    )
    sec3_q = _html_table(
        [
            "#",
            "数据集",
            "题目 ID",
            "题型",
            "Top K",
            "状态",
            "指标",
            "得分",
            "结果",
            "实际召回",
            "错误",
        ],
        [
            [
                row["index"],
                row["dataset_name"],
                row["query_id"],
                row["canonical_family"] or row["raw_family"] or "—",
                row["top_k"],
                row["status"],
                row["metric_name"] or "—",
                _fmt_num(row["score"], digits=4),
                row["result_label"],
                _fmt_num(row["actual_k"]),
                row["error"] or "—",
            ]
            for row in s3["questions"]
        ],
    )
    sec4_sum = _html_table(
        [
            "阶段",
            "上游请求",
            "输入 Token",
            "输出 Token",
            "LLM 总 Token",
            "逻辑 Token（含缓存）",
            "Embedding Token",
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
                ("history_build", "history_build（灌历史）"),
                ("retrieval", "retrieval（检索）"),
                ("answer", "answer（作答）"),
                ("judge", "judge（判分）"),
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
    )
    sec4_q = _html_table(
        [
            "数据集",
            "题目 ID",
            "Top K",
            "共享题数",
            "灌历史(原)",
            "灌历史(摊)",
            "检索",
            "作答",
            "判分",
            "单题查询 LLM",
            "均摊总 LLM",
            "均摊 Embed",
        ],
        [
            [
                r["dataset_name"],
                r["query_id"],
                r["top_k"],
                r["history_shared_by"],
                _fmt_num(r["stages"]["history_build_raw"]["total_tokens"]),
                _fmt_num(r["stages"]["history_build_allocated"]["total_tokens"]),
                _fmt_num(r["stages"]["retrieval"]["total_tokens"]),
                _fmt_num(r["stages"]["answer"]["total_tokens"]),
                _fmt_num(r["stages"]["judge"]["total_tokens"]),
                _fmt_num(r["query_llm_total_tokens"]),
                _fmt_num(r["allocated_llm_total_tokens"]),
                _fmt_num(r["allocated_embedding_tokens"]),
            ]
            for r in s4["questions"]
        ],
    )
    sec5_q = _html_table(
        [
            "数据集",
            "题目 ID",
            "Top K",
            "共享题数",
            "灌历史(原 s)",
            "灌历史(摊 s)",
            "检索 (s)",
            "作答 (s)",
            "判分 (s)",
            "查询总计 (s)",
            "均摊总计 (s)",
        ],
        [
            [
                r["dataset_name"],
                r["query_id"],
                r["top_k"],
                r["history_shared_by"],
                _fmt_num(r["stages_seconds"]["history_build_raw"], digits=2),
                _fmt_num(r["stages_seconds"]["history_build_allocated"], digits=2),
                _fmt_num(r["stages_seconds"]["retrieval"], digits=2),
                _fmt_num(r["stages_seconds"]["answer"], digits=2),
                _fmt_num(r["stages_seconds"]["judge"], digits=2),
                _fmt_num(r["query_total_seconds"], digits=2),
                _fmt_num(r["allocated_total_seconds"], digits=2),
            ]
            for r in s5["questions"]
        ],
    )
    sec6_sum = _html_table(
        [
            "缓存类型",
            "查库数",
            "命中数",
            "未命中数",
            "绕过数",
            "命中率",
            "上游实发",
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
                f"省 {_fmt_num(lc['saved_requests'])} 请求 / {_fmt_num(lc['saved_tokens'])} token",
            ],
            [
                "Embedding 向量缓存（按文本）",
                _fmt_num(ec["item_lookups"]),
                _fmt_num(ec["item_hits"]),
                _fmt_num(ec["item_misses"]),
                _fmt_num(ec["item_bypass"]),
                _fmt_pct(ec["item_hit_rate_percent"]),
                f"{_fmt_num(ec['upstream_requests'])} 批 / {_fmt_num(ec['upstream_items'])} 条",
                f"省 {_fmt_num(ec['saved_items'])} 条向量化",
            ],
            [
                "Embedding 向量缓存（按批次）",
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
    sec6_phase = _html_table(
        [
            "执行阶段",
            "LLM 命中 / 查库",
            "LLM 命中率",
            "Embedding 命中 / 查库",
            "Embedding 命中率",
        ],
        [
            [
                phase,
                f"{_fmt_num(lc['by_phase'][phase]['hits'])} / {_fmt_num(lc['by_phase'][phase]['lookups'])}",
                _fmt_pct(lc["by_phase"][phase]["hit_rate_percent"]),
                f"{_fmt_num(ec['by_phase'][phase]['item_hits'])} / {_fmt_num(ec['by_phase'][phase]['item_lookups'])}",
                _fmt_pct(ec["by_phase"][phase]["item_hit_rate_percent"]),
            ]
            for phase in ("history_build", "query_eval")
        ],
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日记忆评测报告 · {escape(s1["subject_name"])} · {escape(s2["config_group"])}</title>
<style>
:root{{--ink:#162d35;--muted:#4d656c;--line:#d2dde0;--accent:#00685c;--bg:#f5f7f6;--card:#f8fbfa}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 system-ui,-apple-system,sans-serif}}
main{{max-width:1280px;margin:0 auto;padding:28px clamp(14px,3vw,44px) 56px;background:#fff}}
header{{border-bottom:3px solid var(--accent);padding-bottom:14px;margin-bottom:20px}}
h1{{margin:4px 0 8px;font-size:clamp(22px,3vw,32px);line-height:1.25}}
h2{{margin:30px 0 10px;font-size:20px;border-left:4px solid var(--accent);padding-left:10px}}
h3{{margin:18px 0 8px;font-size:16px;color:var(--muted)}}
p.note{{color:var(--muted);font-size:13.5px;margin:6px 0 12px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px;margin:18px 0}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}}
.card .label{{font-size:12px;color:var(--muted)}}
.card .val{{font-size:20px;font-weight:700;color:var(--accent);margin:4px 0}}
.card .sub{{font-size:12.5px;color:var(--muted)}}
.scroll{{overflow-x:auto;margin:8px 0 16px}}
table{{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}}
th,td{{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}}
th{{background:#eaf3f0;white-space:nowrap}}
tbody tr:nth-child(even){{background:#f9fbfb}}
nav{{display:flex;flex-wrap:wrap;gap:14px;font-size:13.5px;margin-top:8px}}
a{{color:var(--accent)}}
footer{{margin-top:30px;padding-top:12px;border-top:1px solid var(--line);color:var(--muted);font-size:12.5px}}
</style>
</head>
<body><main>
<header>
  <div>每日评测固定格式报告 · {escape(s1["run_date"])}</div>
  <h1>{escape(s1["subject_name"])} — {escape(s2["config_group"])}</h1>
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
<section id="s3"><h2>3. 每道题的结果与总正确率（主档 Top {s3["primary_cutoff"]}）</h2>
  <h3>按数据集原生指标汇总</h3>{sec3_ds}
  <h3>每道题结果明细</h3>{sec3_q}
</section>
<section id="s4"><h2>4. 每道题的 Token 消耗（分阶段）</h2>
  <p class="note">{escape(s4["accounting_note"])}</p>
  <h3>分阶段 Token 汇总</h3>{sec4_sum}
  <h3>每道题分阶段 Token 明细</h3>{sec4_q}
</section>
<section id="s5"><h2>5. 每道题的执行时间（分阶段）</h2>
  <p class="note">{escape(s5["accounting_note"])}</p>
  {sec5_q}
</section>
<section id="s6"><h2>6. LLM 缓存与 Embedding 缓存命中率统计</h2>
  {sec6_sum}
  <h3>按执行阶段统计</h3>{sec6_phase}
</section>
<footer>
  生成时间：{escape(report["generated_at"])} · Schema v{report["schema_version"]} · SHA-256: {escape(report["report_content_sha256"])} ·
  <a href="daily_eval_report.json">JSON</a> · <a href="daily_eval_report.md">Markdown</a>
</footer>
</main></body></html>
"""


def write_daily_report(
    report: Mapping[str, Any], output_dir: str | Path
) -> dict[str, str]:
    root = Path(output_dir)
    json_path = root / REPORT_FILENAMES[0]
    md_path = root / REPORT_FILENAMES[1]
    html_path = root / REPORT_FILENAMES[2]
    _atomic_write_text(
        json_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    )
    _atomic_write_text(md_path, render_daily_report_markdown(report))
    _atomic_write_text(html_path, render_daily_report_html(report))
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
        "html_path": str(html_path.resolve()),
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
) -> tuple[QuestionInfo, ...]:
    items = []
    for qid in sorted(query_docs):
        doc = query_docs[qid]
        q = doc["query"]
        ev = q.get("evaluation") or {}
        items.append(
            QuestionInfo(
                query_id=qid,
                source_id=str(doc["source_id"]),
                history_id=str(q["history_id"]),
                canonical_family=str(q.get("canonical_family", "")),
                raw_family=str(q.get("raw_family", "")),
                question=str(q.get("question", "")),
                reference_answers=tuple(
                    str(x) for x in (ev.get("reference_answers") or ())
                ),
                rubric_items=tuple(str(x) for x in (ev.get("rubric_items") or ())),
                options=tuple(str(x) for x in (ev.get("answer_options") or ())),
            )
        )
    return tuple(items)


def collect_agent_memory_run(
    run_dir: str | Path,
    *,
    include: Sequence[str | Path] = (),
    run_spec_override: Mapping[str, Any] | None = None,
) -> SubjectRunData:
    """Collect canonical metrics and per-question telemetry from an Agent Memory run directory."""
    root = Path(run_dir).resolve()
    attempts = [root, *[Path(item).resolve() for item in include]]
    spec = dict(run_spec_override or {})
    if not spec and (root / "run-spec.json").is_file():
        spec = _read_json(root / "run-spec.json")
    identity = (
        _read_json(root / "mini8-run.json")
        if (root / "mini8-run.json").is_file()
        else {}
    )
    cache_dep = (
        _read_json(root / "cache-deployment.json")
        if (root / "cache-deployment.json").is_file()
        else {}
    )
    manifest = (
        _read_json(root / "mini8-selection-manifest.json")
        if (root / "mini8-selection-manifest.json").is_file()
        else {}
    )

    canonical_dir = root / "artifacts" / "canonical"
    history_docs, query_docs = _load_canonical_fixtures(canonical_dir)
    questions = _questions_from_docs(query_docs)
    source_by_history = {
        hid: str(doc["source_id"]) for hid, doc in history_docs.items()
    }

    # Determine cutoffs
    spec_cg = (
        spec.get("config_group")
        if isinstance(spec.get("config_group"), Mapping)
        else {}
    )
    raw_cutoffs = spec_cg.get("cutoffs") or spec.get("scored_cutoffs")
    observed_cutoffs: set[int] = set()

    # Read outcomes from query-results (and qa-recovery/artifacts if present)
    outcomes_by_key: dict[tuple[str, int], CutoffOutcome] = {}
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
            payload = _read_json(path)
            for depth_str, row in (payload.get("cutoffs") or {}).items():
                k = int(depth_str)
                observed_cutoffs.add(k)
                ev = row.get("evaluation") or {}
                qid = str(ev.get("query_id", ""))
                if not qid:
                    continue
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
                ans_ms = metrics.get("answer_latency_ms")
                jdg_ms = metrics.get("judge_latency_ms")
                actual_k = metrics.get("retrieved_context_count")
                outcomes_by_key[key] = CutoffOutcome(
                    query_id=qid,
                    source_id=str(ev.get("source_id", "")),
                    history_id=str(ev.get("history_id", "")),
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
                )

    cutoffs = tuple(sorted(int(c) for c in (raw_cutoffs or observed_cutoffs or (50,))))
    primary_cutoff = int(
        spec_cg.get("primary_cutoff") or (50 if 50 in cutoffs else cutoffs[-1])
    )

    # Scan run_store + worker folders for history build durations and cache events
    history_build_seconds: dict[str, float] = {}
    history_status: dict[str, str] = {}
    all_events: list[TelemetryEvent] = []
    started_dts: list[datetime] = []
    ended_dts: list[datetime] = []

    for run in attempts:
        db_path = run / "runtime" / "run_store.sqlite3"
        job_rows: list[tuple[str, str, str, str | None, str, str | None]] = []
        if db_path.is_file():
            with closing(
                sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as db:
                job_rows = list(
                    db.execute(
                        "SELECT job_id,kind,history_id,query_id,status,updated_at "
                        "FROM evaluation_jobs ORDER BY kind,history_id,query_id"
                    )
                )
        else:
            # Fallback: discover from runtime/jobs/*.json
            for jf in sorted((run / "runtime" / "jobs").glob("*.json")):
                j = _read_json(jf).get("job") or {}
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

        for job_id, kind, hid, qid, status, updated_at in job_rows:
            src = source_by_history.get(hid, "")
            folder = run / "canonical-worker" / kind / job_id
            claim_file = run / "runtime" / "jobs" / f"{job_id}.json"
            claimed_str = (
                _read_json(claim_file).get("job", {}).get("updated_at")
                if claim_file.is_file()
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

            if kind == "history_build":
                history_status[hid] = status
                wall_sec: float | None = None
                add_metrics = folder / "add_metrics.json"
                if add_metrics.is_file():
                    wm = _read_json(add_metrics).get("wall_ms")
                    if isinstance(wm, (int, float)):
                        wall_sec = float(wm) / 1000.0
                if wall_sec is None and (folder / "history-events.jsonl").is_file():
                    ev_ms = [
                        float(item["wall_ms"])
                        for item in _iter_jsonl(folder / "history-events.jsonl")
                        if item.get("state") == "written"
                        and isinstance(item.get("wall_ms"), (int, float))
                    ]
                    if ev_ms:
                        wall_sec = sum(ev_ms) / 1000.0
                if wall_sec is None and claimed_dt and ended_dt:
                    wall_sec = max(0.0, (ended_dt - claimed_dt).total_seconds())
                if wall_sec is not None:
                    history_build_seconds[hid] = (
                        history_build_seconds.get(hid, 0.0) + wall_sec
                    )

            # Collect cache-events from worker folder (and optional qa-recovery/<job_id>)
            receipt_dirs = [folder]
            rec_folder = run / "qa-recovery" / job_id
            if kind == "query_eval" and rec_folder.is_dir():
                receipt_dirs.append(rec_folder)
            for receipt_dir in receipt_dirs:
                for row in _iter_jsonl(receipt_dir / "cache-events.jsonl"):
                    stage = str(row.get("stage", ""))
                    if kind == "history_build":
                        phase = "history_build"
                    elif stage == "embedding":
                        phase = "retrieval"
                    elif stage in ("answer", "judge"):
                        phase = stage
                    else:
                        phase = str(
                            row.get("phase") or STAGE_TO_PHASE.get(stage, "retrieval")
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

            # Record failed/blocked query jobs without query-result artifact
            if kind == "query_eval" and qid and (folder / "outcome.json").is_file():
                out_doc = _read_json(folder / "outcome.json")
                for k in cutoffs:
                    if (qid, k) not in outcomes_by_key:
                        outcomes_by_key[(qid, k)] = CutoffOutcome(
                            query_id=qid,
                            source_id=src,
                            history_id=hid,
                            top_k=k,
                            status=str(out_doc.get("status", status)),
                            error=str(out_doc.get("error", "")) or None,
                        )

    histories = tuple(
        HistoryInfo(
            history_id=hid,
            source_id=str(doc["source_id"]),
            event_count=len(doc["history"]["events"]),
            build_seconds=history_build_seconds.get(hid),
            status=history_status.get(hid, "unknown"),
        )
        for hid, doc in sorted(history_docs.items())
    )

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

    # Assemble subject & config_group metadata
    spec_subject = (
        spec.get("subject") if isinstance(spec.get("subject"), Mapping) else {}
    )
    subject_meta = {
        "subject_id": spec_subject.get("subject_id", "agent_memory"),
        "subject_name": spec_subject.get("subject_name", "Agent Memory"),
        "subject_type": spec_subject.get("subject_type", "agent_memory"),
        "repository": spec_subject.get(
            "repository", "https://gitcode.com/openJiuwen/agent-memory.git"
        ),
        "commit": spec_subject.get("commit") or spec.get("sut") or "",
        "kit_commit": spec_subject.get("kit_commit") or spec.get("kit") or "",
    }

    if spec_cg:
        config_group_meta = dict(spec_cg)
    else:
        config_group_meta = {
            "name": spec.get("feature_arm") or "baseline",
            "description": "",
            "method_fingerprint": identity.get("method_fingerprint")
            or spec.get("method")
            or "",
            "deployment_id": identity.get("deployment_id") or "",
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
                "feature_arm": spec.get("feature_arm", "baseline"),
            },
            "cache_policy": {
                "llm_cache_mode": "read-write",
                "embedding_cache_mode": "read-write",
                "cache_dir": cache_dep.get("cache_dir", ""),
            },
        }

    run_date = str(
        spec.get("run_date")
        or (
            min(started_dts).astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
            if started_dts
            else datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
        )
    )
    return SubjectRunData(
        subject=subject_meta,
        config_group=config_group_meta,
        selection={
            "selection_key": manifest.get("selection_key")
            or spec.get("selection", {}).get("selection_key", ""),
            "selection_digest": manifest.get("selection_digest")
            or spec.get("selection", {}).get("selection_digest", ""),
        },
        run_id=str(spec.get("run_id") or identity.get("run_id") or root.name),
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
        spec = _read_json(root / "run-spec.json")
    identity = (
        _read_json(root / "identity.json") if (root / "identity.json").is_file() else {}
    )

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
    questions = _questions_from_docs(query_docs)
    source_by_history = {
        hid: str(doc["source_id"]) for hid, doc in history_docs.items()
    }

    # History build durations
    history_build_seconds: dict[str, float] = {}
    history_status: dict[str, str] = {}
    for path in sorted(root.glob("history-*.json")):
        item = _read_json(path)
        hid = str(item["history"])
        history_status[hid] = str(item.get("status", "unknown"))
        if isinstance(item.get("wall_ms"), (int, float)):
            history_build_seconds[hid] = float(item["wall_ms"]) / 1000.0
        elif isinstance(item.get("seconds"), (int, float)):
            history_build_seconds[hid] = float(item["seconds"])

    # Retrieval durations
    retrieval_seconds: dict[str, float] = {}
    for path in sorted(root.glob("evidence-*.json")):
        item = _read_json(path)
        qid = str(item["query"])
        if isinstance(item.get("wall_ms"), (int, float)):
            retrieval_seconds[qid] = float(item["wall_ms"]) / 1000.0
        elif isinstance(item.get("seconds"), (int, float)):
            retrieval_seconds[qid] = float(item["seconds"])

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
    for result_path in sorted(root.glob("scores/*/*/result.json")):
        row = _read_json(result_path)
        qid = str(row["query"])
        hid = str(row["history"])
        src = str(row["source"])
        k = int(row["depth"])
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
    timing = (
        _read_json(root / "timing.json") if (root / "timing.json").is_file() else {}
    )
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

    run_date = str(
        spec.get("run_date") or datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    )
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


def detect_subject_type(run_dir: Path) -> str:
    spec_path = run_dir / "run-spec.json"
    if spec_path.is_file():
        spec = _read_json(spec_path)
        subj = spec.get("subject")
        if isinstance(subj, Mapping) and subj.get("subject_type") in {
            "agent_memory",
            "competitor",
        }:
            return str(subj["subject_type"])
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
    kind = subject_type or detect_subject_type(root)
    if kind == "competitor":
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
