"""Markdown renderer for paired two-run diff reports."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from mem_eval_workbench.reporting.formatters import fmt_num, fmt_pct, md_cell

_RET_GATE_BASIS_LABELS: dict[str, str] = {
    "paired_both_cold_net_ms": "同题冷请求净耗时 P95",
    "paired_both_warm_net_ms": "同题暖缓存净耗时 P95",
    "paired_local_engine_ms": "本地引擎检索 P95（冷暖占比不可比，自动降级至本地引擎）",
    "paired_all_net_ms": "配对检索净耗时 P95",
}

_WRITE_GATE_BASIS_LABELS: dict[str, str] = {
    "per_turn_add_ack_ms": "同步单轮写入接口 P95（add_ack_ms）",
    "per_turn_add_ready_ms": "异步单轮写入就绪 P95（add_ready_ms）",
    "per_history_effective_turn_ms": "按历史均摊写入 P95（含异步排空 effective_turn_ms）",
}


def fmt_latency_gate_basis_note(lat_cmp: Mapping[str, Any]) -> str:
    """Format a concise human-readable note explaining the active latency gate bases."""
    parts: list[str] = []
    ret_basis = str(lat_cmp.get("retrieval_gate_basis") or "").strip()
    if ret_basis:
        parts.append(f"检索门禁口径：{_RET_GATE_BASIS_LABELS.get(ret_basis, ret_basis)}")
    lw = lat_cmp.get("write") if isinstance(lat_cmp.get("write"), Mapping) else {}
    w_basis = str(lw.get("gate_basis") or "").strip()
    if w_basis:
        parts.append(f"写入门禁口径：{_WRITE_GATE_BASIS_LABELS.get(w_basis, w_basis)}")
    return " · ".join(parts)


def _md_group_section(
    title: str,
    col_label: str,
    rows: list[Mapping[str, Any]],
    name_key: str,
) -> list[str]:
    if not rows:
        return []
    lines = [
        title,
        "",
        f"| {col_label} | 配对题数 | Base 均分 | Head 均分 | 净变化 | 修复 / 退化 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            f"| {md_cell(row[name_key])} | {row['paired_count']} | "
            f"{fmt_pct(row['base_mean_score_percent'])} | "
            f"{fmt_pct(row['head_mean_score_percent'])} | "
            f"{fmt_pct(row['delta_mean_score_percent'], signed=True)} | "
            f"+{row['improved']} / -{row['regressed']} |"
        )
    lines.append("")
    return lines


def _md_config_diff_section(cfg_diff: Mapping[str, Any]) -> list[str]:
    if not cfg_diff.get("changes"):
        return []
    lines = ["## 0. 配置与模型差异（Config Diff）", ""]
    if cfg_diff.get("judge_changed"):
        b_m = cfg_diff.get("base_judge_model")
        h_m = cfg_diff.get("head_judge_model")
        lines.extend(
            [
                f"> **注意：Judge 判分模型发生变化**（`{b_m}` → `{h_m}`），"
                "分数变化可能受判分口径影响。",
                "",
            ]
        )
    lines.extend(["| 参数路径 | 变更 | Base | Head |", "| --- | --- | --- | --- |"])
    for ch in cfg_diff["changes"][:30]:
        b_val = json.dumps(ch.get("base"), ensure_ascii=False)
        h_val = json.dumps(ch.get("head"), ensure_ascii=False)
        lines.append(
            f"| `{md_cell(ch['path'])}` | {md_cell(ch['kind'])} | "
            f"`{md_cell(b_val)}` | `{md_cell(h_val)}` |"
        )
    lines.append("")
    return lines


def _md_latency_section(lat_cmp: Mapping[str, Any]) -> list[str]:
    if not lat_cmp:
        return []
    lw = lat_cmp.get("write") or {}
    lr = lat_cmp.get("retrieval_paired_net_ms") or {}
    ll = lat_cmp.get("retrieval_paired_local_ms") or {}
    le = lat_cmp.get("user_e2e_paired_seconds") or {}
    le_cold = lat_cmp.get("user_e2e_paired_both_cold_seconds") or {}
    cache_cmp = lat_cmp.get("cache_comparability") or {}
    basis_note = fmt_latency_gate_basis_note(lat_cmp)
    lines = ["## 配对时延对比（写入 / 检索 / 用户侧 E2E）", ""]
    if isinstance(cache_cmp, Mapping) and not cache_cmp.get("comparable", True):
        lines.extend(
            [
                f"> **⚠️ 时延不可直接对比（`{cache_cmp.get('status')}`）**："
                f"{cache_cmp.get('message')}",
                "",
            ]
        )
    if basis_note:
        lines.extend([f"> {basis_note}", ""])

    def _p(node: Mapping[str, Any], side: str, digits: int) -> str:
        sub = node.get(side) or {}
        return (
            f"{fmt_num(sub.get('p50'), digits=digits)} / {fmt_num(sub.get('p95'), digits=digits)}"
        )

    lines.extend(
        [
            "| 指标 | 样本数 | Base | Head | 相对变化 |",
            "| --- | ---: | ---: | ---: | ---: |",
            f"| 写入单轮 P50 / P95（ms/turn） | — | "
            f"{fmt_num(lw.get('base_ack_p50_ms'), digits=1)} / "
            f"{fmt_num(lw.get('base_ack_p95_ms'), digits=1)} | "
            f"{fmt_num(lw.get('head_ack_p50_ms'), digits=1)} / "
            f"{fmt_num(lw.get('head_ack_p95_ms'), digits=1)} | "
            f"{fmt_pct(lw.get('delta_ack_p95_pct'), signed=True)} (P95) |",
            f"| 写入端到端均摊（含异步排空，ms/turn） | — | "
            f"{fmt_num(lw.get('base_effective_mean_ms'), digits=1)} | "
            f"{fmt_num(lw.get('head_effective_mean_ms'), digits=1)} | "
            f"{fmt_pct(lw.get('delta_effective_mean_pct'), signed=True)} |",
            f"| 配对检索净耗时 P50 / P95（ms） | {lr.get('paired_count', 0)} | "
            f"{_p(lr, 'base', 1)} | {_p(lr, 'head', 1)} | "
            f"{fmt_pct(lr.get('delta_p95_pct'), signed=True)} (P95) |",
            f"| 配对检索本地引擎 P50 / P95（ms） | {ll.get('paired_count', 0)} | "
            f"{_p(ll, 'base', 1)} | {_p(ll, 'head', 1)} | "
            f"{fmt_pct(ll.get('delta_p95_pct'), signed=True)} (P95) |",
            f"| 配对用户侧 E2E P50 / P95（s，不含判分） | {le.get('paired_count', 0)} | "
            f"{_p(le, 'base', 2)} | {_p(le, 'head', 2)} | "
            f"{fmt_pct(le.get('delta_p95_pct'), signed=True)} (P95) |",
        ]
    )
    if (le_cold.get("paired_count") or 0) > 0:
        lines.append(
            f"| 配对用户侧 E2E P50 / P95（s，双冷无缓存） | {le_cold.get('paired_count', 0)} | "
            f"{_p(le_cold, 'base', 2)} | {_p(le_cold, 'head', 2)} | "
            f"{fmt_pct(le_cold.get('delta_p95_pct'), signed=True)} (P95) |"
        )
    lines.append("")
    return lines


def _md_unpaired_section(unpaired: Mapping[str, Any]) -> list[str]:
    rows: list[tuple[str, Mapping[str, Any]]] = []
    buckets = (
        ("仅 Base 完成", "base_only"),
        ("仅 Head 完成", "head_only"),
        ("双边均未完成", "both_incomplete"),
    )
    for label, key in buckets:
        for item in unpaired.get(key) or ():
            if isinstance(item, Mapping):
                rows.append((label, item))
    if not rows:
        return []
    lines = [
        "",
        "<details>",
        (
            f"<summary>未进入配对交集的单边/未完成题目隔离清单"
            f"（共 {len(rows)} 题，点击展开）</summary>"
        ),
        "",
        "| 隔离分组 | 题目 ID | 数据集 | Base 状态 | Head 状态 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for label, item in rows:
        b_st = item.get("base_status") or (item.get("base") or {}).get("status")
        h_st = item.get("head_status") or (item.get("head") or {}).get("status")
        lines.append(
            f"| {label} | `{md_cell(item.get('query_id'))}` | "
            f"{md_cell(item.get('dataset_name') or item.get('source_id'))} | "
            f"{md_cell(b_st)} | {md_cell(h_st)} |"
        )
    lines.extend(["", "</details>"])
    return lines


def render_daily_diff_markdown(diff_doc: Mapping[str, Any]) -> str:
    """Render a paired diff document into Markdown."""
    base, head = diff_doc["base"], diff_doc["head"]
    ps, gate = diff_doc["paired_summary"], diff_doc["regression_gate"]
    cutoff_k = (diff_doc.get("cutoff") or {}).get("base", base.get("primary_cutoff", 50))
    gate_txt = "通过 (PASS)" if gate["passed"] else "触发回归告警 (FAIL)"
    cost = diff_doc["cost_comparison"]
    lines = [
        f"# 同题配对 Diff 报告：{md_cell(base['label'])} vs {md_cell(head['label'])}",
        "",
        f"> 生成时间：{diff_doc['generated_at']} | 检索深度：**Top {cutoff_k}** | "
        f"门禁结论：**{gate_txt}**",
        "",
        "## 1. 运行元信息与配对总览",
        "",
        "| 维度 | Base（基准） | Head（对比） | 变化 |",
        "| --- | --- | --- | --- |",
        f"| 运行目录 | `{md_cell(base['run_dir'])}` | `{md_cell(head['run_dir'])}` | — |",
        f"| 日期 / Commit | {md_cell(base['run_date'])} / `{md_cell(base['commit'] or '—')}` | "
        f"{md_cell(head['run_date'])} / `{md_cell(head['commit'] or '—')}` | — |",
        f"| 原始完成题数 | {base['succeeded_questions']}/{base['planned_questions']} | "
        f"{head['succeeded_questions']}/{head['planned_questions']} | "
        f"共同配对 **{ps['paired_count']}** 题 |",
        f"| **配对均分** | **{fmt_pct(ps['base_mean_score_percent'])}** | "
        f"**{fmt_pct(ps['head_mean_score_percent'])}** | "
        f"**{fmt_pct(ps['delta_mean_score_percent'], signed=True)}** |",
        f"| 配对对错题正确率 | {fmt_pct(ps['base_binary_accuracy_percent'])} | "
        f"{fmt_pct(ps['head_binary_accuracy_percent'])} | "
        f"{fmt_pct(ps['delta_binary_accuracy_percent'], signed=True)} |",
        f"| 胜负统计 | 退化 **{ps['regressed_count']}** 题 | 修复 **{ps['improved_count']}** 题 | "
        f"净胜 {ps['net_wins']:+d} 题（持平 {ps['unchanged_count']}） |",
        f"| 总耗时（秒） | {fmt_num(base['total_wall_seconds'], digits=1)} | "
        f"{fmt_num(head['total_wall_seconds'], digits=1)} | "
        f"{fmt_num(cost['total_wall_seconds']['delta'], digits=1)} |",
        f"| LLM Token | {fmt_num(base['llm_total_tokens'])} | "
        f"{fmt_num(head['llm_total_tokens'])} | "
        f"{fmt_num(cost['llm_total_tokens']['delta'])} |",
        "",
    ]
    if gate["triggered_rules"]:
        lines.extend(["### 回归告警触发项", ""])
        lines.extend(f"- **{rule['rule']}**：{rule['message']}" for rule in gate["triggered_rules"])
        lines.append("")
    lines.extend(
        _md_group_section(
            "## 2. 分数据集配对对比", "数据集", diff_doc["by_dataset"], "dataset_name"
        )
    )
    lines.extend(_md_config_diff_section(diff_doc.get("config_diff") or {}))
    lines.extend(
        _md_group_section(
            "## 2.5 分题型配对对比", "题型", diff_doc.get("by_family") or [], "family_label"
        )
    )
    if diff_doc["root_cause_transitions"]:
        lines.extend(
            [
                "## 3. 根因迁移矩阵",
                "",
                "| Base 根因 | → | Head 根因 | 题数 | 方向 |",
                "| --- | :---: | --- | ---: | --- |",
            ]
        )
        for tr in diff_doc["root_cause_transitions"]:
            lines.append(
                f"| {md_cell(tr['from_label'])} | → | {md_cell(tr['to_label'])} | "
                f"{tr['count']} | {md_cell(tr['direction'])} |"
            )
        lines.append("")
    lines.extend(_md_latency_section(diff_doc.get("latency_comparison") or {}))
    changed_qs = [q for q in diff_doc["questions"] if q["change"] != "unchanged"]
    lines.extend([f"## 4. 变化题目明细（共 {len(changed_qs)} 题）", ""])
    if changed_qs:
        lines.extend(
            [
                "| 变化 | 题目 ID | 数据集 | 题型 | Base 分数/根因 | Head 分数/根因 | 分差 |",
                "| --- | --- | --- | --- | --- | --- | ---: |",
            ]
        )
        for q in changed_qs:
            tag = "退化" if q["change"] == "regressed" else "修复"
            lines.append(
                f"| {tag} | `{md_cell(q['query_id'])}` | {md_cell(q['dataset_name'])} | "
                f"{md_cell(q['family_label'])} | "
                f"{md_cell(q['base']['result_label'])}（{md_cell(q['base']['diag_label'])}） | "
                f"{md_cell(q['head']['result_label'])}（{md_cell(q['head']['diag_label'])}） | "
                f"{q['delta_score']:+.3f} |"
            )
    else:
        lines.append("配对题目中无任何分数变化。")
    lines.extend(_md_unpaired_section(diff_doc.get("unpaired") or {}))
    lines.append("")
    return "\n".join(lines)
