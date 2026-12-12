"""Data models, token/cache bucket accumulators, accuracy, and latency profiling helpers."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from mem_eval.metrics.latency_stats import (
    HISTORY_LENGTH_BUCKETS,
    WriteHistoryInput,
    classify_write_history,
    compute_distribution,
    history_length_bucket,
    is_finite_number,
)
from mem_eval_workbench.reporting.formatters import round_opt
from mem_eval_workbench.reporting.migrations import DAILY_REPORT_SCHEMA_VERSION
from mem_eval_workbench.reporting.report_models import (
    DAILY_REPORT_KIND,
    FINE_STAGES,
    REPORT_FILENAMES,
    STAGE_TO_PHASE,
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    TelemetryEvent,
)
from mem_eval_workbench.reporting.theme import DATASET_LABELS


@dataclass
class _WriteProfileState:
    """Mutable accumulator for write-latency profiling across histories."""

    ack_ms: list[float] = field(default_factory=list)
    first_ms: list[float] = field(default_factory=list)
    steady_ms: list[float] = field(default_factory=list)
    ready_ms: list[float] = field(default_factory=list)
    eff_ms: list[float] = field(default_factory=list)
    drain_ms: list[float] = field(default_factory=list)
    tps_vals: list[float] = field(default_factory=list)
    by_length: dict[str, dict[str, Any]] = field(default_factory=dict)
    totals: dict[str, Any] = field(default_factory=dict)
    modes_seen: set[str] = field(default_factory=set)
    grans_seen: set[str] = field(default_factory=set)


def rate_pair(hits: int, lookups: int) -> tuple[float | None, float | None]:
    """Return ``(ratio, percent)`` for cache hits/lookups, or ``(None, None)``."""
    if lookups <= 0:
        return None, None
    ratio = hits / lookups
    return round(ratio, 6), round(ratio * 100.0, 2)


def empty_token_bucket() -> dict[str, int]:
    """Return a zeroed token & request accounting bucket."""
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


def empty_llm_cache_bucket() -> dict[str, int]:
    """Return a zeroed LLM response cache counter bucket."""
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


def empty_embed_cache_bucket() -> dict[str, int]:
    """Return a zeroed embedding cache counter bucket."""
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


def empty_latency_telemetry() -> dict[str, Any]:
    """Return a zeroed transport/admission/upstream latency telemetry bucket."""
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


def finalize_llm_cache(bucket: Mapping[str, int]) -> dict[str, Any]:
    """Attach computed hit rate fields to an LLM cache bucket."""
    hit_rate, hit_pct = rate_pair(bucket["hits"], bucket["lookups"])
    return {**bucket, "hit_rate": hit_rate, "hit_rate_percent": hit_pct}


def finalize_embed_cache(bucket: Mapping[str, int]) -> dict[str, Any]:
    """Attach computed item and batch hit rate fields to an embedding cache bucket."""
    item_rate, item_pct = rate_pair(bucket["item_hits"], bucket["item_lookups"])
    batch_rate, batch_pct = rate_pair(bucket["fully_cached_batches"], bucket["batch_lookups"])
    return {
        **bucket,
        "item_hit_rate": item_rate,
        "item_hit_rate_percent": item_pct,
        "batch_full_hit_rate": batch_rate,
        "batch_full_hit_rate_percent": batch_pct,
    }


def _usage_triple(usage: Mapping[str, Any]) -> tuple[int, int, int]:
    prompt_t = int(usage.get("prompt_tokens", 0) or 0)
    comp_t = int(usage.get("completion_tokens", 0) or 0)
    total_t = int(usage.get("total_tokens", 0) or (prompt_t + comp_t))
    return prompt_t, comp_t, total_t


def accumulate_token_bucket(bucket: dict[str, int], event: Mapping[str, Any]) -> None:
    """Fold one telemetry event into a token bucket."""
    stage = str(event.get("stage", ""))
    bucket["requests"] += 1
    upstream = int(event.get("upstream", 0) or 0)
    bucket["upstream_requests"] += upstream
    usage = event["usage"] if isinstance(event.get("usage"), Mapping) else {}
    cached_usage = event["cached_usage"] if isinstance(event.get("cached_usage"), Mapping) else {}
    if stage == "embedding":
        if upstream:
            bucket["embedding_tokens"] += int(
                usage.get("total_tokens", 0) or usage.get("prompt_tokens", 0) or 0
            )
        return
    if upstream:
        p, c, t = _usage_triple(usage)
        bucket["prompt_tokens"] += p
        bucket["completion_tokens"] += c
        bucket["total_tokens"] += t
        bucket["logical_prompt_tokens"] += p
        bucket["logical_completion_tokens"] += c
        bucket["logical_total_tokens"] += t
    elif cached_usage:
        p, c, t = _usage_triple(cached_usage)
        bucket["logical_prompt_tokens"] += p
        bucket["logical_completion_tokens"] += c
        bucket["logical_total_tokens"] += t


def accumulate_llm_cache(bucket: dict[str, int], event: Mapping[str, Any]) -> None:
    """Fold one LLM telemetry event into a cache statistics bucket."""
    lookups = int(event.get("lookups", 0) or 0)
    hits = int(event.get("hits", 0) or 0)
    misses = int(event.get("misses", max(0, lookups - hits)) or 0)
    bypass = int(event.get("bypass", 1 if lookups == 0 else 0) or 0)
    bucket["requests"] += 1
    bucket["lookups"] += lookups
    bucket["hits"] += hits
    bucket["misses"] += misses
    bucket["bypass"] += bypass
    bucket["upstream_requests"] += int(event.get("upstream", 0) or 0)
    bucket["saved_requests"] += hits
    if hits > 0:
        cached_usage = (
            event["cached_usage"] if isinstance(event.get("cached_usage"), Mapping) else {}
        )
        _, _, saved_t = _usage_triple(cached_usage)
        bucket["saved_tokens"] += saved_t
    if event.get("status") != 200:
        bucket["errors"] += 1


def accumulate_embed_cache(bucket: dict[str, int], event: Mapping[str, Any]) -> None:
    """Fold one embedding telemetry event into an embedding cache statistics bucket."""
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
    usage = event["usage"] if isinstance(event.get("usage"), Mapping) else {}
    if upstream:
        bucket["embedding_tokens"] += int(
            usage.get("total_tokens", 0) or usage.get("prompt_tokens", 0) or 0
        )
    if status != 200:
        bucket["errors"] += 1


def accumulate_latency_telemetry(bucket: dict[str, Any], raw_ev: Mapping[str, Any]) -> None:
    """Fold transport wall, upstream HTTP, and admission wait timings into a bucket."""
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
        bucket["upstream_http_ms"] += max(0.0, float(wm))
    bucket["upstream_calls"] += up
    bucket["lookups"] += int(raw_ev.get("lookups", 0) or 0)
    bucket["hits"] += int(raw_ev.get("hits", 0) or 0)
    bucket["misses"] += int(raw_ev.get("misses", 0) or 0)


def format_result_label(outcome: CutoffOutcome) -> str:
    """Return canonical Chinese/numeric result label for a single cutoff outcome."""
    if outcome.status != "succeeded":
        return f"未完成({outcome.status})"
    if outcome.passed is True:
        return "对"
    if outcome.passed is False:
        return "错"
    if outcome.score is not None:
        return f"{outcome.score:.3f}"
    return "—"


def accuracy_summary_for_outcomes(
    outcomes: Sequence[CutoffOutcome],
    planned_count: int,
) -> dict[str, Any]:
    """Aggregate overall, binary, continuous, and per-dataset accuracy metrics."""
    succeeded = [item for item in outcomes if item.status == "succeeded"]
    failed = [item for item in outcomes if item.status == "failed"]
    blocked = [item for item in outcomes if item.status == "blocked"]

    scored_vals = [
        float(item.score)
        for item in succeeded
        if item.score is not None and math.isfinite(float(item.score))
    ]
    binary = [item for item in succeeded if item.passed is not None]
    binary_correct = sum(1 for item in binary if item.passed)
    continuous = [
        item
        for item in succeeded
        if item.passed is None and item.score is not None and math.isfinite(float(item.score))
    ]
    overall_mean = (sum(scored_vals) / len(scored_vals)) if scored_vals else None
    overall_planned = (sum(scored_vals) / planned_count) if planned_count > 0 else None
    binary_acc = (binary_correct / len(binary)) if binary else None
    cont_mean = (
        sum(float(item.score) for item in continuous if item.score is not None) / len(continuous)
        if continuous
        else None
    )

    by_source: dict[str, list[CutoffOutcome]] = defaultdict(list)
    for item in outcomes:
        by_source[item.source_id].append(item)
    by_dataset = [_dataset_accuracy_row(src, by_source[src]) for src in sorted(by_source)]

    return {
        "planned_questions": planned_count,
        "succeeded_questions": len(succeeded),
        "failed_questions": len(failed),
        "blocked_questions": len(blocked),
        "incomplete_questions": max(0, max(planned_count, len(outcomes)) - len(succeeded)),
        "overall_mean_score": round_opt(overall_mean, 6),
        "overall_mean_score_percent": round_opt(
            overall_mean * 100.0 if overall_mean is not None else None, 2
        ),
        "overall_mean_score_planned": round_opt(overall_planned, 6),
        "overall_mean_score_planned_percent": round_opt(
            overall_planned * 100.0 if overall_planned is not None else None, 2
        ),
        "binary_correct": binary_correct,
        "binary_total": len(binary),
        "binary_accuracy": round_opt(binary_acc, 6),
        "binary_accuracy_percent": round_opt(
            binary_acc * 100.0 if binary_acc is not None else None, 2
        ),
        "continuous_count": len(continuous),
        "continuous_mean_score": round_opt(cont_mean, 6),
        "by_dataset": by_dataset,
    }


def _dataset_accuracy_row(src: str, rows: Sequence[CutoffOutcome]) -> dict[str, Any]:
    valid = [
        r
        for r in rows
        if r.status == "succeeded" and r.score is not None and math.isfinite(float(r.score))
    ]
    metrics = sorted({r.metric_name for r in valid if r.metric_name})
    src_binary = [r for r in valid if r.passed is not None]
    src_pass = sum(1 for r in src_binary if r.passed) if src_binary else None
    mean_v = (
        (sum(float(r.score) for r in valid if r.score is not None) / len(valid)) if valid else None
    )
    return {
        "source_id": src,
        "dataset_name": DATASET_LABELS.get(src, src),
        "metric_name": metrics[0] if len(metrics) == 1 else ", ".join(metrics),
        "planned_questions": len(rows),
        "succeeded_questions": len(valid),
        "binary_correct": src_pass,
        "binary_total": len(src_binary),
        "mean_score": round_opt(mean_v, 6),
    }


def build_write_latency_profile(
    histories: Sequence[HistoryInfo],
    history_latency_telemetry: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], list[float]]:
    """Build ``latency_profile['write']`` and collect ``history_build`` duration samples."""
    history_build_samples: list[float] = []
    state = _WriteProfileState(
        by_length={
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
        },
        totals={
            "wall_ms": 0.0,
            "turns": 0,
            "upstream_ms": 0.0,
            "admission_ms": 0.0,
            "transport_ms": 0.0,
            "has_adm": False,
            "reused": 0,
            "incomplete": 0,
        },
    )

    for hist in sorted(histories, key=lambda item: (item.source_id, item.history_id)):
        if hist.write_reused:
            state.totals["reused"] += 1
            continue
        if str(hist.status or "").strip().lower() in {"failed", "blocked", "cancelled"}:
            state.totals["incomplete"] += 1
            continue
        if hist.build_seconds is not None:
            history_build_samples.append(float(hist.build_seconds))
        h_wall_ms = float(hist.build_seconds) * 1000.0 if hist.build_seconds is not None else None
        h_prof = classify_write_history(
            WriteHistoryInput(
                history_wall_ms=h_wall_ms,
                turn_ack_ms=hist.turn_ack_ms,
                turn_ready_ms=hist.turn_ready_ms,
                deferred_build_wall_ms=hist.deferred_build_wall_ms,
                has_queued_state=hist.has_queued_state,
                event_count=hist.event_count,
                write_granularity=hist.write_granularity,
            )
        )
        _record_write_history_samples(
            state, hist, h_prof, history_latency_telemetry.get(hist.history_id)
        )

    write_mode = (
        "async"
        if "async" in state.modes_seen
        else ("sync" if "sync" in state.modes_seen else "unknown")
    )
    write_gran = (
        "batch"
        if "batch" in state.grans_seen and "turn" not in state.grans_seen
        else ("mixed" if len(state.grans_seen) > 1 else next(iter(state.grans_seen), "turn"))
    )
    w_turns = int(state.totals["turns"])
    w_wall = float(state.totals["wall_ms"])
    weighted_eff = round(w_wall / w_turns, 3) if w_turns > 0 and w_wall > 0.0 else None
    overall_tps = round(w_turns / (w_wall / 1000.0), 3) if w_turns > 0 and w_wall > 0.0 else None
    return (
        {
            "write_mode": write_mode,
            "write_granularity": write_gran,
            "histories_count": len(history_build_samples),
            "reused_histories_count": state.totals["reused"],
            "incomplete_histories_count": state.totals["incomplete"],
            "turns_count": w_turns,
            "add_ack_ms": compute_distribution(state.ack_ms, digits=2),
            "first_turn_ack_ms": compute_distribution(state.first_ms, digits=2),
            "steady_turn_ack_ms": compute_distribution(state.steady_ms, digits=2),
            "add_ready_ms": compute_distribution(state.ready_ms, digits=2),
            "effective_turn_ms": compute_distribution(state.eff_ms, digits=2),
            "weighted_effective_turn_ms": weighted_eff,
            "async_drain_ms": compute_distribution(state.drain_ms, digits=2),
            "turns_per_second": compute_distribution(state.tps_vals, digits=3),
            "overall_turns_per_second": overall_tps,
            "transport_totals_ms": {
                "history_wall_ms": round(w_wall, 2),
                "sum_upstream_http_ms": round(float(state.totals["upstream_ms"]), 2),
                "sum_admission_wait_ms": (
                    round(float(state.totals["admission_ms"]), 2)
                    if state.totals["has_adm"]
                    else None
                ),
                "sum_transport_wall_ms": round(float(state.totals["transport_ms"]), 2),
            },
            "by_history_length": [
                {
                    "bucket": wb["bucket"],
                    "label": wb["label"],
                    "histories": wb["histories"],
                    "turns": wb["turns"],
                    "add_ack_ms": compute_distribution(wb["ack_ms"], digits=2),
                    "effective_turn_ms": compute_distribution(wb["effective_turn_ms"], digits=2),
                    "history_build_seconds": compute_distribution(wb["history_wall_s"], digits=2),
                }
                for wb in state.by_length.values()
                if wb["histories"] > 0
            ],
        },
        history_build_samples,
    )


def _record_write_history_samples(
    state: _WriteProfileState,
    hist: HistoryInfo,
    h_prof: Mapping[str, Any],
    h_tel: Mapping[str, Any] | None,
) -> None:
    valid_ack = [float(v) for v in hist.turn_ack_ms if is_finite_number(v) and float(v) >= 0.0]
    if h_prof["history_wall_ms"] is not None:
        state.modes_seen.add(str(h_prof["write_mode"]))
        state.grans_seen.add(str(h_prof["write_granularity"]))
        state.totals["wall_ms"] += float(h_prof["history_wall_ms"])
        state.totals["turns"] += int(h_prof["turns_count"])
    state.ack_ms.extend(valid_ack)
    if h_prof["first_turn_ack_ms"] is not None:
        state.first_ms.append(float(h_prof["first_turn_ack_ms"]))
    state.steady_ms.extend(h_prof["steady_turn_ack_ms"])
    if h_prof["turn_ready_ms"]:
        state.ready_ms.extend(h_prof["turn_ready_ms"])
    elif h_prof["write_mode"] == "sync":
        state.ready_ms.extend(valid_ack)
    if h_prof["effective_turn_ms"] is not None:
        state.eff_ms.append(float(h_prof["effective_turn_ms"]))
    if h_prof["async_drain_ms"] is not None and float(h_prof["async_drain_ms"]) > 0.0:
        state.drain_ms.append(float(h_prof["async_drain_ms"]))
    if h_prof["turns_per_second"] is not None:
        state.tps_vals.append(float(h_prof["turns_per_second"]))

    bkey, _ = history_length_bucket(hist.event_count)
    wb = state.by_length[bkey]
    if h_prof["history_wall_ms"] is not None:
        wb["histories"] += 1
        wb["turns"] += int(h_prof["turns_count"])
        wb["history_wall_s"].append(float(h_prof["history_wall_ms"]) / 1000.0)
    wb["ack_ms"].extend(valid_ack)
    if h_prof["effective_turn_ms"] is not None:
        wb["effective_turn_ms"].append(float(h_prof["effective_turn_ms"]))

    if h_tel:
        state.totals["upstream_ms"] += float(h_tel["upstream_http_ms"])
        state.totals["admission_ms"] += float(h_tel["admission_wait_ms"])
        state.totals["transport_ms"] += float(h_tel["transport_wall_ms"])
        if h_tel["has_admission_field"]:
            state.totals["has_adm"] = True


__all__ = [
    "DAILY_REPORT_KIND",
    "DAILY_REPORT_SCHEMA_VERSION",
    "FINE_STAGES",
    "REPORT_FILENAMES",
    "STAGE_TO_PHASE",
    "CutoffOutcome",
    "HistoryInfo",
    "QuestionInfo",
    "SubjectRunData",
    "TelemetryEvent",
    "accumulate_embed_cache",
    "accumulate_latency_telemetry",
    "accumulate_llm_cache",
    "accumulate_token_bucket",
    "accuracy_summary_for_outcomes",
    "build_write_latency_profile",
    "empty_embed_cache_bucket",
    "empty_latency_telemetry",
    "empty_llm_cache_bucket",
    "empty_token_bucket",
    "finalize_embed_cache",
    "finalize_llm_cache",
    "format_result_label",
    "rate_pair",
]
