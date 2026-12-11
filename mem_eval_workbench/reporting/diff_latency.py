"""Paired latency comparison, cache comparability checks, and latency gates."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mem_eval.metrics.latency_stats import (
    DEFAULT_LATENCY_GATE_MIN_SAMPLES,
    LatencyGateInput,
    compute_distribution,
    compute_relative_increase_pct,
    evaluate_latency_gate,
)
from mem_eval_workbench.reporting.diff_extract import (
    extract_row_retrieval_ms,
    extract_row_user_e2e_s,
    opt_delta,
)
from mem_eval_workbench.reporting.formatters import fmt_pct, is_finite_number


@dataclass(frozen=True)
class LatencyComparisonInput:
    """Inputs required to evaluate paired retrieval, E2E, and write latency comparisons."""

    base_doc: Mapping[str, Any]
    head_doc: Mapping[str, Any]
    base_meta: Mapping[str, Any]
    head_meta: Mapping[str, Any]
    paired_rows: Sequence[Mapping[str, Any]]
    base_dur_rows: Mapping[tuple[str, str], Mapping[str, Any]]
    head_dur_rows: Mapping[tuple[str, str], Mapping[str, Any]]
    max_retrieval_p95_increase_pct: float | None = None
    max_add_turn_p95_increase_pct: float | None = None


def _dist_pair(b_vals: list[float], h_vals: list[float], digits: int = 2) -> dict[str, Any]:
    bd = compute_distribution(b_vals, digits=digits)
    hd = compute_distribution(h_vals, digits=digits)
    return {
        "paired_count": min(bd["count"], hd["count"]),
        "base": bd,
        "head": hd,
        "delta_p50": opt_delta(bd["p50"], hd["p50"], digits),
        "delta_p50_pct": compute_relative_increase_pct(bd["p50"], hd["p50"]),
        "delta_p95": opt_delta(bd["p95"], hd["p95"], digits),
        "delta_p95_pct": compute_relative_increase_pct(bd["p95"], hd["p95"]),
    }


def _build_cache_comparability(
    base_meta: Mapping[str, Any], head_meta: Mapping[str, Any]
) -> dict[str, Any]:
    base_hit = (
        float(base_meta["llm_cache_hit_rate_percent"])
        if is_finite_number(base_meta.get("llm_cache_hit_rate_percent"))
        else None
    )
    head_hit = (
        float(head_meta["llm_cache_hit_rate_percent"])
        if is_finite_number(head_meta.get("llm_cache_hit_rate_percent"))
        else None
    )
    hit_delta = opt_delta(base_hit, head_hit, 2)
    warnings: list[str] = []
    has_base_hit = base_hit is not None and base_hit > 0.0
    has_head_hit = head_hit is not None and head_hit > 0.0
    if has_base_hit or has_head_hit:
        warnings.append("cache_hit_rate_nonzero")
    if hit_delta is not None and abs(hit_delta) > 5.0:
        warnings.append("cache_hit_rate_diff_exceeds_5pct")
    comparable = not warnings
    msg = (
        ""
        if comparable
        else (
            f"LLM 缓存命中率 Base={fmt_pct(base_hit)} / Head={fmt_pct(head_hit)}"
            f"（差值 {fmt_pct(hit_delta, signed=True)}）；含缓存命中的端到端/总耗时变化"
            "不可直接归因为算法加速，请优先参考双冷/本地引擎口径或在 cache_mode=bypass 下复测。"
        )
    )
    return {
        "comparable": comparable,
        "status": "comparable" if comparable else "not_comparable_due_to_cache",
        "warnings": warnings,
        "base_llm_cache_hit_rate_percent": base_hit,
        "head_llm_cache_hit_rate_percent": head_hit,
        "delta_llm_cache_hit_rate_percent": hit_delta,
        "message": msg,
    }


def _collect_paired_series(
    inp: LatencyComparisonInput,
) -> dict[str, tuple[list[float], list[float]]]:
    series: dict[str, tuple[list[float], list[float]]] = {
        k: ([], []) for k in ("ret", "local", "cold", "warm", "e2e", "e2e_cold")
    }
    for pr in inp.paired_rows:
        pkey = (pr["source_id"], pr["query_id"])
        b_row, h_row = inp.base_dur_rows.get(pkey), inp.head_dur_rows.get(pkey)
        b_ret, b_loc, b_state = extract_row_retrieval_ms(b_row)
        h_ret, h_loc, h_state = extract_row_retrieval_ms(h_row)
        if b_ret is not None and h_ret is not None:
            series["ret"][0].append(b_ret)
            series["ret"][1].append(h_ret)
            if b_state == "cold" and h_state == "cold":
                series["cold"][0].append(b_ret)
                series["cold"][1].append(h_ret)
            elif b_state == "warm" and h_state == "warm":
                series["warm"][0].append(b_ret)
                series["warm"][1].append(h_ret)
        if b_loc is not None and h_loc is not None:
            series["local"][0].append(b_loc)
            series["local"][1].append(h_loc)
        b_e2e, h_e2e = extract_row_user_e2e_s(b_row), extract_row_user_e2e_s(h_row)
        if b_e2e is not None and h_e2e is not None:
            series["e2e"][0].append(b_e2e)
            series["e2e"][1].append(h_e2e)
            b_ans = str((b_row or {}).get("answer_cache_state") or "")
            h_ans = str((h_row or {}).get("answer_cache_state") or "")
            both_ans_cold = b_ans == "cold" and h_ans == "cold"
            if both_ans_cold and b_state != "warm" and h_state != "warm":
                series["e2e_cold"][0].append(b_e2e)
                series["e2e_cold"][1].append(h_e2e)
    return series


def _select_retrieval_gate_basis(
    cmps: Mapping[str, dict[str, Any]],
) -> tuple[str, str, dict[str, Any]]:
    candidates = (
        ("cold", "paired_both_cold_net_ms", "配对冷检索 P95"),
        ("warm", "paired_both_warm_net_ms", "配对暖检索 P95"),
        (
            "local",
            "paired_local_engine_ms",
            "配对本地引擎检索 P95（冷暖不可比，自动降级至本地引擎）",
        ),
    )
    for key, basis, label in candidates:
        if cmps[key]["paired_count"] >= DEFAULT_LATENCY_GATE_MIN_SAMPLES:
            return basis, label, cmps[key]
    return "paired_all_net_ms", "配对检索净耗时 P95", cmps["ret"]


def _build_write_latency_section(
    base_doc: Mapping[str, Any],
    head_doc: Mapping[str, Any],
    max_increase_pct: float | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    b_s5 = base_doc.get("5_question_duration_by_stage") or {}
    h_s5 = head_doc.get("5_question_duration_by_stage") or {}
    base_lp = (b_s5.get("latency_profile") or {}).get("write") or {}
    head_lp = (h_s5.get("latency_profile") or {}).get("write") or {}
    base_mode = str(base_lp.get("write_mode") or "unknown")
    head_mode = str(head_lp.get("write_mode") or "unknown")
    b_ack = base_lp.get("add_ack_ms") if isinstance(base_lp.get("add_ack_ms"), Mapping) else {}
    h_ack = head_lp.get("add_ack_ms") if isinstance(head_lp.get("add_ack_ms"), Mapping) else {}
    b_ready = (
        base_lp.get("add_ready_ms") if isinstance(base_lp.get("add_ready_ms"), Mapping) else {}
    )
    h_ready = (
        head_lp.get("add_ready_ms") if isinstance(head_lp.get("add_ready_ms"), Mapping) else {}
    )
    b_eff = (
        base_lp.get("effective_turn_ms")
        if isinstance(base_lp.get("effective_turn_ms"), Mapping)
        else {}
    )
    h_eff = (
        head_lp.get("effective_turn_ms")
        if isinstance(head_lp.get("effective_turn_ms"), Mapping)
        else {}
    )
    if base_mode == "async" or head_mode == "async":
        ready_n = min(int(b_ready.get("count") or 0), int(h_ready.get("count") or 0))
        if ready_n >= DEFAULT_LATENCY_GATE_MIN_SAMPLES:
            w_basis, w_label = "per_turn_add_ready_ms", "单轮写入就绪 P95（含异步抽取）"
            b_p95, h_p95, w_n = b_ready.get("p95"), h_ready.get("p95"), ready_n
        else:
            w_basis, w_label = "per_history_effective_turn_ms", "历史均摊写入 P95（含异步排空）"
            b_p95, h_p95 = b_eff.get("p95"), h_eff.get("p95")
            w_n = min(int(b_eff.get("count") or 0), int(h_eff.get("count") or 0))
    else:
        w_basis, w_label = "per_turn_add_ack_ms", "单轮写入 P95"
        b_p95, h_p95 = b_ack.get("p95"), h_ack.get("p95")
        w_n = min(int(b_ack.get("count") or 0), int(h_ack.get("count") or 0))
    b_reused = int(base_lp.get("reused_histories_count") or 0)
    h_reused = int(head_lp.get("reused_histories_count") or 0)
    reused = b_reused > 0 or h_reused > 0
    gate_eval = evaluate_latency_gate(
        LatencyGateInput(
            rule_name="max_add_turn_p95_increase_pct",
            label=w_label,
            base_ms=b_p95,
            head_ms=h_p95,
            sample_count=w_n,
            max_increase_pct=max_increase_pct,
        )
    )
    rule_hit = (
        {
            "rule": "max_add_turn_p95_increase_pct",
            "basis": w_basis,
            "threshold": float(max_increase_pct),
            "actual": gate_eval["increase_pct"],
            "message": gate_eval["message"],
        }
        if gate_eval.get("triggered") and not reused and max_increase_pct is not None
        else None
    )
    section = {
        "base_mode": base_mode,
        "head_mode": head_mode,
        "base_reused_histories": b_reused,
        "head_reused_histories": h_reused,
        "comparability_status": ("not_comparable_due_to_history_reuse" if reused else "comparable"),
        "not_comparable_due_to_history_reuse": reused,
        "gate_basis": w_basis,
        "base_ack_p50_ms": b_ack.get("p50"),
        "head_ack_p50_ms": h_ack.get("p50"),
        "delta_ack_p50_pct": compute_relative_increase_pct(b_ack.get("p50"), h_ack.get("p50")),
        "base_ack_p95_ms": b_ack.get("p95"),
        "head_ack_p95_ms": h_ack.get("p95"),
        "delta_ack_p95_pct": compute_relative_increase_pct(b_ack.get("p95"), h_ack.get("p95")),
        "base_effective_mean_ms": base_lp.get("weighted_effective_turn_ms"),
        "head_effective_mean_ms": head_lp.get("weighted_effective_turn_ms"),
        "delta_effective_mean_pct": compute_relative_increase_pct(
            base_lp.get("weighted_effective_turn_ms"),
            head_lp.get("weighted_effective_turn_ms"),
        ),
        "gate": gate_eval,
    }
    return section, rule_hit


def build_latency_comparison(
    inp: LatencyComparisonInput,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build the full ``latency_comparison`` block and any triggered latency gate rules."""
    series = _collect_paired_series(inp)
    cmps = {
        "ret": _dist_pair(*series["ret"], digits=1),
        "local": _dist_pair(*series["local"], digits=1),
        "cold": _dist_pair(*series["cold"], digits=1),
        "warm": _dist_pair(*series["warm"], digits=1),
        "e2e": _dist_pair(*series["e2e"], digits=3),
        "e2e_cold": _dist_pair(*series["e2e_cold"], digits=3),
    }
    ret_basis, ret_label, ret_pair = _select_retrieval_gate_basis(cmps)
    ret_gate = evaluate_latency_gate(
        LatencyGateInput(
            rule_name="max_retrieval_p95_increase_pct",
            label=ret_label,
            base_ms=ret_pair["base"]["p95"],
            head_ms=ret_pair["head"]["p95"],
            sample_count=ret_pair["paired_count"],
            max_increase_pct=inp.max_retrieval_p95_increase_pct,
        )
    )
    rules: list[dict[str, Any]] = []
    if ret_gate.get("triggered") and inp.max_retrieval_p95_increase_pct is not None:
        rules.append(
            {
                "rule": "max_retrieval_p95_increase_pct",
                "basis": ret_basis,
                "threshold": float(inp.max_retrieval_p95_increase_pct),
                "actual": ret_gate["increase_pct"],
                "message": ret_gate["message"],
            }
        )
    write_cmp, write_hit = _build_write_latency_section(
        inp.base_doc, inp.head_doc, inp.max_add_turn_p95_increase_pct
    )
    if write_hit is not None:
        rules.append(write_hit)
    section = {
        "write": write_cmp,
        "retrieval_paired_net_ms": cmps["ret"],
        "retrieval_paired_local_ms": cmps["local"],
        "retrieval_paired_both_cold_ms": cmps["cold"],
        "retrieval_paired_both_warm_ms": cmps["warm"],
        "retrieval_gate_basis": ret_basis,
        "retrieval_gate": ret_gate,
        "user_e2e_paired_seconds": cmps["e2e"],
        "user_e2e_paired_both_cold_seconds": cmps["e2e_cold"],
        "cache_comparability": _build_cache_comparability(inp.base_meta, inp.head_meta),
    }
    return section, rules
