"""Telemetry aggregation and Section 4/6 assembly for daily evaluation reports."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from mem_eval_workbench.reporting.report_diagnostics import (
    FINE_STAGES,
    STAGE_TO_PHASE,
    TelemetryEvent,
    accumulate_embed_cache,
    accumulate_latency_telemetry,
    accumulate_llm_cache,
    accumulate_token_bucket,
    empty_embed_cache_bucket,
    empty_latency_telemetry,
    empty_llm_cache_bucket,
    empty_token_bucket,
    finalize_embed_cache,
    finalize_llm_cache,
)

S4_ACCOUNTING_NOTE = (
    "记忆构建阶段统计所属对话历史的建库实际消耗；同一历史被多道题目共享时，同时列出原始值与按题"
    "均摊值，所有题目均摊值之和与本次运行真实总消耗严格一致。缓存命中的请求实际消耗记为 0，"
    "含缓存命中的等效消耗另行统计。"
)


@dataclass
class TelemetryAgg:
    """Aggregated token, latency, and cache counters across a run."""

    stage_totals: dict[str, dict[str, int]] = field(
        default_factory=lambda: {
            "history_build": empty_token_bucket(),
            "retrieval": empty_token_bucket(),
            "answer": empty_token_bucket(),
            "judge": empty_token_bucket(),
        }
    )
    fine_totals: dict[str, dict[str, int]] = field(
        default_factory=lambda: {stage: empty_token_bucket() for stage in FINE_STAGES}
    )
    history_tokens: dict[str, dict[str, int]] = field(default_factory=dict)
    query_retrieval_tokens: dict[str, dict[str, int]] = field(default_factory=dict)
    query_cutoff_stage_tokens: dict[tuple[str, int | None, str], dict[str, int]] = field(
        default_factory=lambda: defaultdict(empty_token_bucket)
    )
    query_cutoff_stage_wall_ms: dict[tuple[str, int | None, str], float] = field(
        default_factory=lambda: defaultdict(float)
    )
    history_latency: dict[str, dict[str, Any]] = field(
        default_factory=lambda: defaultdict(empty_latency_telemetry)
    )
    query_latency: dict[tuple[str, int | None, str], dict[str, Any]] = field(
        default_factory=lambda: defaultdict(empty_latency_telemetry)
    )
    llm_cache_total: dict[str, int] = field(default_factory=empty_llm_cache_bucket)
    llm_cache_by_stage: dict[str, dict[str, int]] = field(
        default_factory=lambda: {
            stage: empty_llm_cache_bucket() for stage in FINE_STAGES if stage != "embedding"
        }
    )
    llm_cache_by_phase: dict[str, dict[str, int]] = field(
        default_factory=lambda: {
            "history_build": empty_llm_cache_bucket(),
            "query_eval": empty_llm_cache_bucket(),
        }
    )
    llm_cache_by_dataset: dict[str, dict[str, int]] = field(
        default_factory=lambda: defaultdict(empty_llm_cache_bucket)
    )
    embed_cache_total: dict[str, int] = field(default_factory=empty_embed_cache_bucket)
    embed_cache_by_phase: dict[str, dict[str, int]] = field(
        default_factory=lambda: {
            "history_build": empty_embed_cache_bucket(),
            "query_eval": empty_embed_cache_bucket(),
        }
    )
    embed_cache_by_dataset: dict[str, dict[str, int]] = field(
        default_factory=lambda: defaultdict(empty_embed_cache_bucket)
    )


def _route_event_to_entity(agg: TelemetryAgg, ev: TelemetryEvent, phase: str) -> None:
    raw = ev.raw
    wall_ms = raw.get("wall_ms")
    if phase == "history_build" and ev.history_id:
        accumulate_token_bucket(
            agg.history_tokens.setdefault(ev.history_id, empty_token_bucket()), raw
        )
        accumulate_latency_telemetry(agg.history_latency[ev.history_id], raw)
    elif phase == "retrieval" and ev.query_id:
        accumulate_token_bucket(
            agg.query_retrieval_tokens.setdefault(ev.query_id, empty_token_bucket()), raw
        )
        accumulate_latency_telemetry(agg.query_latency[(ev.query_id, None, "retrieval")], raw)
        if isinstance(wall_ms, (int, float)):
            agg.query_cutoff_stage_wall_ms[(ev.query_id, None, "retrieval")] += float(wall_ms)
    elif phase in ("answer", "judge") and ev.query_id:
        key = (ev.query_id, ev.top_k, phase)
        accumulate_token_bucket(agg.query_cutoff_stage_tokens[key], raw)
        accumulate_latency_telemetry(agg.query_latency[key], raw)
        if isinstance(wall_ms, (int, float)):
            agg.query_cutoff_stage_wall_ms[key] += float(wall_ms)


def aggregate_telemetry(
    events: Sequence[TelemetryEvent],
    history_ids: Sequence[str],
    query_ids: Sequence[str],
) -> TelemetryAgg:
    """Accumulate all telemetry events into stage, entity, and cache buckets."""
    agg = TelemetryAgg()
    agg.history_tokens = {hid: empty_token_bucket() for hid in history_ids}
    agg.query_retrieval_tokens = {qid: empty_token_bucket() for qid in query_ids}
    for ev in events:
        raw, stage = ev.raw, ev.stage
        phase = (
            ev.phase if ev.phase in agg.stage_totals else STAGE_TO_PHASE.get(stage, "history_build")
        )
        coarse_phase = "history_build" if phase == "history_build" else "query_eval"
        accumulate_token_bucket(agg.stage_totals[phase], raw)
        accumulate_token_bucket(agg.fine_totals.setdefault(stage, empty_token_bucket()), raw)
        _route_event_to_entity(agg, ev, phase)
        if stage == "embedding":
            accumulate_embed_cache(agg.embed_cache_total, raw)
            accumulate_embed_cache(agg.embed_cache_by_phase[coarse_phase], raw)
            accumulate_embed_cache(agg.embed_cache_by_dataset[ev.source_id], raw)
        else:
            accumulate_llm_cache(agg.llm_cache_total, raw)
            accumulate_llm_cache(
                agg.llm_cache_by_stage.setdefault(stage, empty_llm_cache_bucket()), raw
            )
            accumulate_llm_cache(agg.llm_cache_by_phase[coarse_phase], raw)
            accumulate_llm_cache(agg.llm_cache_by_dataset[ev.source_id], raw)
    return agg


def resolve_stage_tokens(
    agg: TelemetryAgg,
    qid: str,
    top_k: int,
    num_cutoffs: int,
    has_tagged: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve answer and judge token buckets for one ``(query_id, top_k)``."""
    if has_tagged:
        return (
            agg.query_cutoff_stage_tokens.get((qid, top_k, "answer"), empty_token_bucket()),
            agg.query_cutoff_stage_tokens.get((qid, top_k, "judge"), empty_token_bucket()),
        )
    a_raw = agg.query_cutoff_stage_tokens.get((qid, None, "answer"), empty_token_bucket())
    j_raw = agg.query_cutoff_stage_tokens.get((qid, None, "judge"), empty_token_bucket())
    return (
        {fld: round(val / num_cutoffs, 2) for fld, val in a_raw.items()},
        {fld: round(val / num_cutoffs, 2) for fld, val in j_raw.items()},
    )


def build_section4_and_6(
    agg: TelemetryAgg, token_rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build Section 4 (token usage) and Section 6 (cache hit stats) payloads."""
    all_llm = empty_token_bucket()
    for bucket in agg.stage_totals.values():
        for fld in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "logical_prompt_tokens",
            "logical_completion_tokens",
            "logical_total_tokens",
            "upstream_requests",
            "requests",
        ):
            all_llm[fld] += bucket[fld]
    embed_fine = agg.fine_totals["embedding"]
    all_llm["requests"] -= embed_fine["requests"]
    all_llm["upstream_requests"] -= embed_fine["upstream_requests"]
    all_embed = {
        "total_tokens": agg.embed_cache_total["embedding_tokens"],
        "upstream_requests": agg.embed_cache_total["upstream_requests"],
        "upstream_items": agg.embed_cache_total["upstream_items"],
    }
    sec4 = {
        "accounting_note": S4_ACCOUNTING_NOTE,
        "totals_by_stage": {
            **agg.stage_totals,
            "all_llm": all_llm,
            "all_embedding": all_embed,
            "fine_grained": agg.fine_totals,
        },
        "questions": token_rows,
    }
    sec6 = {
        "llm_cache": {
            **finalize_llm_cache(agg.llm_cache_total),
            "by_stage": {
                st: finalize_llm_cache(b) for st, b in sorted(agg.llm_cache_by_stage.items())
            },
            "by_phase": {
                ph: finalize_llm_cache(b) for ph, b in sorted(agg.llm_cache_by_phase.items())
            },
            "by_dataset": {
                ds: finalize_llm_cache(b) for ds, b in sorted(agg.llm_cache_by_dataset.items())
            },
        },
        "embedding_cache": {
            **finalize_embed_cache(agg.embed_cache_total),
            "by_phase": {
                ph: finalize_embed_cache(b) for ph, b in sorted(agg.embed_cache_by_phase.items())
            },
            "by_dataset": {
                ds: finalize_embed_cache(b) for ds, b in sorted(agg.embed_cache_by_dataset.items())
            },
        },
    }
    return sec4, sec6
