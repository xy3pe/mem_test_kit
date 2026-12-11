"""Latency profiling and Section 5 duration assembly for daily evaluation reports."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mem_eval.metrics.latency_stats import (
    HISTORY_LENGTH_BUCKETS,
    compute_distribution,
    history_length_bucket,
)
from mem_eval_workbench.reporting.formatters import round_opt
from mem_eval_workbench.reporting.report_diagnostics import (
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    finalize_llm_cache,
)
from mem_eval_workbench.reporting.theme import DATASET_LABELS

S5_ACCOUNTING_NOTE = (
    "记忆构建阶段统计所属对话历史的建库耗时与单轮写入时延（支持同步/异步双口径）；"
    "多题共享历史时同时列出原始耗时与按题均摊耗时。"
    "用户侧端到端（User E2E）= 记忆检索 + 答案生成（不含判分）；"
    "单题评测总耗时 = 记忆检索 + 答案生成 + 自动判分。"
)


@dataclass
class QueryDurationCollector:
    """Mutable accumulator for primary-cutoff retrieval, answer, E2E, and judge latencies."""

    stage_samples: dict[str, list[float]] = field(
        default_factory=lambda: {
            "history_build": [],
            "retrieval": [],
            "answer": [],
            "user_e2e": [],
            "judge": [],
            "query_total": [],
        }
    )
    upstream_samples: dict[str, list[float]] = field(
        default_factory=lambda: {"answer": [], "judge": [], "query_total": []}
    )
    ret_all_ms: list[float] = field(default_factory=list)
    ret_net_ms: list[float] = field(default_factory=list)
    ret_local_ms: list[float] = field(default_factory=list)
    ret_cold_ms: list[float] = field(default_factory=list)
    ret_warm_ms: list[float] = field(default_factory=list)
    ret_local_only_ms: list[float] = field(default_factory=list)
    ret_by_ds: dict[str, dict[str, list[float]]] = field(
        default_factory=lambda: defaultdict(
            lambda: {"all_ms": [], "local_ms": [], "cold_ms": [], "warm_ms": []}
        )
    )
    ret_by_len: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            key: {"bucket": key, "label": label, "all_ms": [], "local_ms": []}
            for key, label, _, _ in HISTORY_LENGTH_BUCKETS
        }
    )
    ret_tot_wall_ms: float = 0.0
    ret_tot_local_ms: float = 0.0
    ret_tot_upstream_ms: float = 0.0
    ret_tot_admission_ms: float = 0.0
    ret_has_admission: bool = False
    e2e_net: list[float] = field(default_factory=list)
    e2e_cold_ans: list[float] = field(default_factory=list)
    e2e_warm_ans: list[float] = field(default_factory=list)
    ans_cold: int = 0
    ans_warm: int = 0
    jdg_cold: int = 0
    jdg_warm: int = 0


def cache_state_from_telemetry(
    tel: Mapping[str, Any] | None, *, local_only_flag: bool = False
) -> str:
    """Classify a stage call's cache state as ``cold``, ``warm``, ``local_only``, or ``unknown``."""
    if tel and tel["upstream_calls"] > 0:
        return "cold"
    if tel and tel["lookups"] > 0:
        return "warm"
    return "local_only" if local_only_flag else "unknown"


def _record_retrieval_samples(
    col: QueryDurationCollector,
    q: QuestionInfo,
    h_info: HistoryInfo | None,
    drow: Mapping[str, Any],
    ret_tel: Mapping[str, Any] | None,
) -> None:
    ret_sec, ret_ms = drow["stages_seconds"]["retrieval"], drow["retrieval_ms"]
    if ret_sec is None or ret_ms is None:
        return
    ret_net_ms, ret_local_ms = drow["retrieval_net_ms"], drow["retrieval_local_ms"]
    ret_state = drow["retrieval_cache_state"]
    col.stage_samples["retrieval"].append(float(ret_sec))
    col.ret_all_ms.append(float(ret_ms))
    if ret_net_ms is not None:
        col.ret_net_ms.append(float(ret_net_ms))
    if ret_local_ms is not None:
        col.ret_local_ms.append(float(ret_local_ms))
        col.ret_tot_local_ms += float(ret_local_ms)
    col.ret_tot_wall_ms += float(ret_ms)
    if ret_tel:
        col.ret_tot_upstream_ms += float(ret_tel["upstream_http_ms"])
        col.ret_tot_admission_ms += float(ret_tel["admission_wait_ms"])
        if ret_tel["has_admission_field"]:
            col.ret_has_admission = True
    if ret_state == "cold":
        cold_v = float(ret_net_ms if ret_net_ms is not None else ret_ms)
        col.ret_cold_ms.append(cold_v)
        col.ret_by_ds[q.source_id]["cold_ms"].append(cold_v)
    elif ret_state == "warm":
        col.ret_warm_ms.append(float(ret_ms))
        col.ret_by_ds[q.source_id]["warm_ms"].append(float(ret_ms))
    elif ret_state == "local_only":
        col.ret_local_only_ms.append(float(ret_ms))
    col.ret_by_ds[q.source_id]["all_ms"].append(float(ret_ms))
    bkey, _ = history_length_bucket(h_info.event_count if h_info is not None else 0)
    col.ret_by_len[bkey]["all_ms"].append(float(ret_ms))
    if ret_local_ms is not None:
        col.ret_by_ds[q.source_id]["local_ms"].append(float(ret_local_ms))
        col.ret_by_len[bkey]["local_ms"].append(float(ret_local_ms))


def _record_answer_e2e_samples(
    col: QueryDurationCollector,
    ans_sec: Any,
    ans_state: str,
    e2e_sec: Any,
    e2e_net: Any,
) -> None:
    if ans_sec is not None:
        col.stage_samples["answer"].append(float(ans_sec))
        if ans_state == "cold":
            col.ans_cold += 1
            col.upstream_samples["answer"].append(float(ans_sec))
        elif ans_state == "warm":
            col.ans_warm += 1
    if e2e_sec is not None:
        col.stage_samples["user_e2e"].append(float(e2e_sec))
        if e2e_net is not None:
            col.e2e_net.append(float(e2e_net))
            if ans_state == "cold":
                col.e2e_cold_ans.append(float(e2e_net))
            elif ans_state == "warm":
                col.e2e_warm_ans.append(float(e2e_net))


def _record_answer_judge_samples(col: QueryDurationCollector, drow: Mapping[str, Any]) -> None:
    st = drow["stages_seconds"]
    ans_state, jdg_state = drow["answer_cache_state"], drow["judge_cache_state"]
    _record_answer_e2e_samples(
        col, st["answer"], ans_state, drow["user_e2e_seconds"], drow["user_e2e_net_seconds"]
    )
    jdg_sec = st["judge"]
    if jdg_sec is not None:
        col.stage_samples["judge"].append(float(jdg_sec))
        if jdg_state == "cold":
            col.jdg_cold += 1
            col.upstream_samples["judge"].append(float(jdg_sec))
        elif jdg_state == "warm":
            col.jdg_warm += 1
    q_tot = drow["query_total_seconds"]
    if q_tot is not None:
        col.stage_samples["query_total"].append(float(q_tot))
        states = (ans_state, jdg_state, drow["retrieval_cache_state"])
        if "warm" not in states and "cold" in states:
            col.upstream_samples["query_total"].append(float(q_tot))


def record_primary_duration_samples(
    col: QueryDurationCollector,
    *,
    q: QuestionInfo,
    h_info: HistoryInfo | None,
    drow: Mapping[str, Any],
    ret_tel: Mapping[str, Any] | None,
) -> None:
    """Record one primary-cutoff duration row into the run-level collector."""
    _record_retrieval_samples(col, q, h_info, drow, ret_tel)
    _record_answer_judge_samples(col, drow)


def build_duration_row(
    q: QuestionInfo,
    outcome: CutoffOutcome | None,
    *,
    ctx: Mapping[str, Any],
) -> tuple[dict[str, Any], Mapping[str, Any] | None]:
    """Build one Section 5 per-question duration row and return retrieval telemetry."""
    top_k: int = ctx["top_k"]
    agg = ctx["agg"]
    has_tagged: bool = ctx["has_tagged"]
    ret_measured = outcome.retrieval_seconds if outcome is not None else None
    ret_sec = ret_measured
    ans_sec = outcome.answer_seconds if outcome is not None else None
    jdg_sec = outcome.judge_seconds if outcome is not None else None
    wall_map = agg.query_cutoff_stage_wall_ms
    if ret_sec is None and (q.query_id, None, "retrieval") in wall_map:
        ret_sec = wall_map[(q.query_id, None, "retrieval")] / 1000.0
    if ans_sec is None and (q.query_id, top_k, "answer") in wall_map:
        ans_sec = wall_map[(q.query_id, top_k, "answer")] / 1000.0
    if jdg_sec is None and (q.query_id, top_k, "judge") in wall_map:
        jdg_sec = wall_map[(q.query_id, top_k, "judge")] / 1000.0

    ret_tel = agg.query_latency.get((q.query_id, None, "retrieval"))
    ans_tel = agg.query_latency.get((q.query_id, top_k if has_tagged else None, "answer"))
    jdg_tel = agg.query_latency.get((q.query_id, top_k if has_tagged else None, "judge"))
    ret_adm_ms = float(ret_tel["admission_wait_ms"]) if ret_tel else 0.0
    ret_transport_ms = float(ret_tel["transport_wall_ms"]) if ret_tel else 0.0
    ret_state = cache_state_from_telemetry(ret_tel, local_only_flag=ctx["has_run_ret_tel"])
    ret_ms = float(ret_sec) * 1000.0 if ret_sec is not None else None
    ret_net_ms = max(0.0, ret_ms - ret_adm_ms) if ret_ms is not None else None
    has_q_ret = bool(ret_tel and ret_tel["has_wall_ms"])
    ret_local_ms = (
        max(0.0, float(ret_measured) * 1000.0 - ret_transport_ms)
        if ret_measured is not None and (has_q_ret or ret_state == "local_only")
        else None
    )
    ans_adm_ms = float(ans_tel["admission_wait_ms"]) if ans_tel else 0.0
    e2e_sec = (
        float(ret_sec) + float(ans_sec) if (ret_sec is not None and ans_sec is not None) else None
    )
    e2e_net = (
        max(0.0, e2e_sec - (ret_adm_ms + ans_adm_ms) / 1000.0) if e2e_sec is not None else None
    )
    h_raw = ctx["h_sec_raw"]
    h_alloc = (h_raw / ctx["hist_div"]) if h_raw is not None else None
    known_q = [v for v in (ret_sec, ans_sec, jdg_sec) if v is not None]
    q_tot = sum(known_q) if known_q else None
    alloc_parts = [v for v in (h_alloc, q_tot) if v is not None]
    return (
        {
            "source_id": q.source_id,
            "dataset_name": DATASET_LABELS.get(q.source_id, q.source_id),
            "query_id": q.query_id,
            "history_id": q.history_id,
            "history_shared_by": ctx["shared_by"],
            "top_k": top_k,
            "stages_seconds": {
                "history_build_raw": round_opt(h_raw, 3),
                "history_build_allocated": round_opt(h_alloc, 3),
                "retrieval": round_opt(ret_sec, 3),
                "answer": round_opt(ans_sec, 3),
                "judge": round_opt(jdg_sec, 3),
            },
            "retrieval_ms": round_opt(ret_ms, 2),
            "retrieval_net_ms": round_opt(ret_net_ms, 2),
            "retrieval_local_ms": round_opt(ret_local_ms, 2),
            "retrieval_cache_state": ret_state,
            "answer_cache_state": cache_state_from_telemetry(ans_tel),
            "judge_cache_state": cache_state_from_telemetry(jdg_tel),
            "user_e2e_seconds": round_opt(e2e_sec, 3),
            "user_e2e_net_seconds": round_opt(e2e_net, 3),
            "query_total_seconds": round_opt(q_tot, 3),
            "allocated_total_seconds": round_opt(sum(alloc_parts) if alloc_parts else None, 3),
        },
        ret_tel,
    )


def assemble_latency_section(
    data: SubjectRunData,
    write_profile: dict[str, Any],
    col: QueryDurationCollector,
    meta: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble Section 5 (summary, latency_profile, and per-question duration rows)."""
    ret_total_n = len(col.ret_all_ms)
    ret_cold_ratio = round(len(col.ret_cold_ms) * 100.0 / ret_total_n, 2) if ret_total_n else None
    ans_cls = col.ans_cold + col.ans_warm
    ans_hit_pct = round(col.ans_warm * 100.0 / ans_cls, 2) if ans_cls else None
    jdg_cls = col.jdg_cold + col.jdg_warm
    jdg_hit_pct = round(col.jdg_warm * 100.0 / jdg_cls, 2) if jdg_cls else None
    llm_cache_tot = finalize_llm_cache(meta["llm_cache_total"])
    stage_sums = {
        k: sum(col.stage_samples[k]) for k in ("history_build", "retrieval", "answer", "judge")
    }
    stage_tot_s = sum(stage_sums.values())
    stage_share = {
        k: (round(v * 100.0 / stage_tot_s, 2) if stage_tot_s > 0 else None)
        for k, v in stage_sums.items()
    }
    succeeded_primary = int(meta["succeeded_primary"])
    eff_qpm = (
        round(succeeded_primary / (float(data.total_wall_seconds) / 60.0), 2)
        if data.total_wall_seconds is not None and float(data.total_wall_seconds) > 0
        else None
    )
    latency_profile = {
        "write": write_profile,
        "retrieval": {
            "all_ms": compute_distribution(col.ret_all_ms, digits=2),
            "net_ms": compute_distribution(col.ret_net_ms, digits=2),
            "local_engine_ms": compute_distribution(col.ret_local_ms, digits=2),
            "cold_ms": compute_distribution(col.ret_cold_ms, digits=2),
            "warm_ms": compute_distribution(col.ret_warm_ms, digits=2),
            "local_only_ms": compute_distribution(col.ret_local_only_ms, digits=2),
            "cold_count": len(col.ret_cold_ms),
            "warm_count": len(col.ret_warm_ms),
            "cold_ratio_percent": ret_cold_ratio,
            "transport_totals_ms": {
                "retrieval_wall_ms": round(col.ret_tot_wall_ms, 2),
                "local_engine_ms": round(col.ret_tot_local_ms, 2),
                "upstream_http_ms": round(col.ret_tot_upstream_ms, 2),
                "admission_wait_ms": (
                    round(col.ret_tot_admission_ms, 2) if col.ret_has_admission else None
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
                for src, vals in sorted(col.ret_by_ds.items())
            ],
            "by_history_length": [
                {
                    "bucket": rb["bucket"],
                    "label": rb["label"],
                    "all_ms": compute_distribution(rb["all_ms"], digits=2),
                    "local_engine_ms": compute_distribution(rb["local_ms"], digits=2),
                }
                for rb in col.ret_by_len.values()
                if rb["all_ms"]
            ],
        },
        "user_e2e": {
            "all_seconds": compute_distribution(col.stage_samples["user_e2e"], digits=4),
            "net_seconds": compute_distribution(col.e2e_net, digits=4),
            "cold_answer_seconds": compute_distribution(col.e2e_cold_ans, digits=4),
            "warm_answer_seconds": compute_distribution(col.e2e_warm_ans, digits=4),
            "answer_cold_count": col.ans_cold,
            "answer_warm_count": col.ans_warm,
            "answer_cache_hit_rate_percent": ans_hit_pct,
        },
        "llm_upstream": {
            "answer_seconds": compute_distribution(col.upstream_samples["answer"], digits=4),
            "judge_seconds": compute_distribution(col.upstream_samples["judge"], digits=4),
            "query_total_seconds": compute_distribution(
                col.upstream_samples["query_total"], digits=4
            ),
            "answer_cold_count": col.ans_cold,
            "answer_warm_count": col.ans_warm,
            "answer_cache_hit_rate_percent": ans_hit_pct,
            "judge_cold_count": col.jdg_cold,
            "judge_warm_count": col.jdg_warm,
            "judge_cache_hit_rate_percent": jdg_hit_pct,
        },
        "benchmark_wall": {
            "run_wall_seconds": round_opt(data.total_wall_seconds, 3),
            "effective_qpm": eff_qpm,
            "stage_time_share_percent": stage_share,
        },
    }
    return {
        "accounting_note": S5_ACCOUNTING_NOTE,
        "summary": {
            "run_wall_seconds": round_opt(data.total_wall_seconds, 3),
            "by_stage_seconds": {
                name: compute_distribution(vals, digits=4)
                for name, vals in col.stage_samples.items()
            },
            "upstream_only_by_stage_seconds": {
                "answer": {
                    **compute_distribution(col.upstream_samples["answer"], digits=4),
                    "upstream_sample_count": len(col.upstream_samples["answer"]),
                    "wall_sample_count": len(col.stage_samples["answer"]),
                    "cache_hit_rate_percent": ans_hit_pct,
                },
                "judge": {
                    **compute_distribution(col.upstream_samples["judge"], digits=4),
                    "upstream_sample_count": len(col.upstream_samples["judge"]),
                    "wall_sample_count": len(col.stage_samples["judge"]),
                    "cache_hit_rate_percent": jdg_hit_pct,
                },
                "query_total": {
                    **compute_distribution(col.upstream_samples["query_total"], digits=4),
                    "upstream_sample_count": len(col.upstream_samples["query_total"]),
                    "wall_sample_count": len(col.stage_samples["query_total"]),
                    "cache_hit_rate_percent": llm_cache_tot.get("hit_rate_percent"),
                },
            },
        },
        "latency_profile": latency_profile,
        "questions": meta["duration_rows"],
    }
