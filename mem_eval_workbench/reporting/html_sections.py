"""Modular HTML section builders for the 6-section daily evaluation report."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import escape
from typing import Any

from mem_eval.metrics.failure_diagnosis import failure_tone
from mem_eval_workbench.reporting.config_view import CONFIG_FILENAME
from mem_eval_workbench.reporting.formatters import (
    as_dict,
    fmt_cache_mode,
    fmt_embed_digest,
    fmt_metric_name,
    fmt_num,
    fmt_pct,
    fmt_system_params,
    fmt_toggle,
)
from mem_eval_workbench.reporting.html_questions import diagnosis_badge_html
from mem_eval_workbench.reporting.report_collectors import mcp_report_rows
from mem_eval_workbench.reporting.theme import render_stacked_bar_html


@dataclass(frozen=True)
class ConfigGroupLink:
    """Trusted hyperlink to the per-report offline read-only configuration snapshot."""

    name: str
    suffix: str = ""

    def html(self) -> str:
        """Render the safe ``<a>`` tag linking to ``daily_eval_config.html``."""
        return (
            f'<a href="{CONFIG_FILENAME}" target="_blank" rel="noopener noreferrer">'
            f"{escape(self.name)}</a>{escape(self.suffix)}"
        )


def config_display_name(group: Mapping[str, Any]) -> str:
    """Return frozen snapshot display name if present, else ``config_group``."""
    ref = as_dict(as_dict(group.get("profile_metadata")).get("config_snapshot"))
    return str(ref.get("name") or group["config_group"])


def _html_value(value: Any) -> str:
    return value.html() if isinstance(value, ConfigGroupLink) else escape(str(value))


def html_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    col_classes: Sequence[str] | None = None,
    table_class: str = "",
) -> str:
    """Render an escaped HTML table with optional column/table CSS classes."""
    head_parts = []
    for idx, h in enumerate(headers):
        cls = (
            col_classes[idx] if col_classes and idx < len(col_classes) and col_classes[idx] else ""
        )
        cls_attr = f' class="{cls}"' if cls else ""
        head_parts.append(
            f"<th{cls_attr}>{'<br>'.join(escape(p) for p in str(h).split(chr(10)))}</th>"
        )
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
    return (
        f'<div class="scroll"><table{tbl_cls}><thead><tr>{"".join(head_parts)}</tr></thead>'
        f"<tbody>{''.join(body_parts)}</tbody></table></div>"
    )


def render_kpi_cards_html(report: Mapping[str, Any]) -> str:
    """Render top KPI summary cards."""
    s1, s2 = report["1_test_subject"], report["2_config_group"]
    acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
    tot = report["4_question_token_usage_by_stage"]["totals_by_stage"]
    dur_sum = report["5_question_duration_by_stage"]["summary"]["by_stage_seconds"]
    lc, ec = (
        report["6_cache_hit_rate_stats"]["llm_cache"],
        report["6_cache_hit_rate_stats"]["embedding_cache"],
    )

    subj_base = (
        ("MCP 独立服务" if s1.get("access_mode") == "mcp" else "SDK 进程内调用")
        if s1["subject_type"] == "agent_memory"
        else "竞品"
    )
    subj_sub = f"{subj_base} · {s1['ref']}" if s1.get("ref") else subj_base
    if s1.get("completion_reason") == "time_boxed" and s1.get("time_limit_seconds"):
        wall_sub = (
            f"已达时限提前收尾（time_boxed · 上限 {float(s1['time_limit_seconds']) / 3600.0:.2f}h）"
        )
    elif s1.get("completion_reason") == "time_boxed":
        wall_sub = "已达时限提前收尾（time_boxed）"
    else:
        wall_sub = (
            f"单题查询均值 {fmt_num(as_dict(dur_sum.get('query_total')).get('mean'), digits=2)} 秒"
        )

    cards = [
        ("测试对象", s1["subject_name"], subj_sub),
        ("配置组", ConfigGroupLink(config_display_name(s2)), f"主评 Top {s2['primary_cutoff']}"),
        (
            "总正确率（均分）",
            fmt_pct(acc["overall_mean_score_percent"]),
            f"对错题 {acc['binary_correct']}/{acc['binary_total']} · "
            f"完成 {acc['succeeded_questions']}/{acc['planned_questions']}",
        ),
        (
            "LLM 实际消耗 Token",
            fmt_num(tot["all_llm"]["total_tokens"]),
            f"含缓存等效 {fmt_num(tot['all_llm']['logical_total_tokens'])} · "
            f"Embedding {fmt_num(tot['all_embedding']['total_tokens'])}",
        ),
        ("整轮总耗时", f"{fmt_num(s1['total_wall_seconds'], digits=2)} 秒", wall_sub),
        (
            "缓存命中率",
            f"LLM {fmt_pct(lc['hit_rate_percent'])}",
            f"Embedding {fmt_pct(ec['item_hit_rate_percent'])}",
        ),
    ]
    return (
        '<div class="cards">'
        + "".join(
            f'<div class="card"><div class="label">{escape(lbl)}</div>'
            f'<div class="val">{_html_value(val)}</div>'
            f'<div class="sub">{escape(str(sub))}</div></div>'
            for lbl, val, sub in cards
        )
        + "</div>"
    )


def render_section1_and_2_html(report: Mapping[str, Any]) -> tuple[str, str]:
    """Render Section 1 (subject) and Section 2 (config group) tables."""
    s1, s2 = report["1_test_subject"], report["2_config_group"]
    sel = as_dict(s1.get("selection"))
    llm_cfg, emb_cfg, cache_cfg = (
        as_dict(s2.get("llm")),
        as_dict(s2.get("embedding")),
        as_dict(s2.get("cache_policy")),
    )
    sec1 = html_table(
        ["字段", "内容"],
        [
            ["测试对象", f"{s1['subject_name']}（{s1['subject_id']}）"],
            [
                "对象类型",
                "Agent Memory（自研）" if s1["subject_type"] == "agent_memory" else "竞品",
            ],
            *mcp_report_rows(s1),
            ["代码仓库", s1.get("repository") or "—"],
            *([] if not s1.get("ref") else [["代码分支 / 引用", str(s1["ref"])]]),
            [
                "被测代码版本 / 评测工具版本",
                f"{s1.get('commit') or '—'} / {s1.get('kit_commit') or '—'}",
            ],
            ["任务编号 / 评测日期", f"{s1['run_id']}（{s1['run_date']}）"],
            ["开始 / 结束时间", f"{s1.get('started_at') or '—'} / {s1.get('finished_at') or '—'}"],
            [
                "评测样本集",
                f"{sel.get('selection_key') or '—'} · 共 {sel.get('dataset_count', 0)} 个数据集 · "
                f"{sel.get('history_count', 0)} 份历史（{fmt_num(sel.get('event_count'))} 条事件）"
                f"· {sel.get('question_count', 0)} 道题",
            ],
        ],
        table_class="kv-table",
    )
    sec2 = html_table(
        ["配置项", "配置值"],
        [
            [
                "配置组",
                ConfigGroupLink(config_display_name(s2), f" — {s2.get('description') or '—'}"),
            ],
            [
                "检索深度档位",
                ", ".join(f"Top {k}" for k in s2["cutoffs"])
                + f"（主评 Top {s2['primary_cutoff']}）",
            ],
            [
                "LLM 模型 / 推理参数",
                f"{llm_cfg.get('model', '—')} @ {llm_cfg.get('endpoint', '—')} · "
                f"最大输出 Token：{fmt_num(llm_cfg.get('max_tokens'))} · "
                f"深度思考：{fmt_toggle(llm_cfg.get('thinking_enabled'))}",
            ],
            [
                "Embedding 模型 / 维度",
                f"{emb_cfg.get('model', '—')}（{fmt_num(emb_cfg.get('dimensions'))} 维，"
                f"模型版本：{fmt_embed_digest(emb_cfg.get('digest'))}）",
            ],
            ["系统参数", fmt_system_params(s2.get("system_params"))],
            [
                "缓存策略",
                f"LLM：{fmt_cache_mode(cache_cfg.get('llm_cache_mode'))} · "
                f"Embedding：{fmt_cache_mode(cache_cfg.get('embedding_cache_mode'))}",
            ],
            ["方法指纹", s2.get("method_fingerprint") or "—"],
        ],
        table_class="kv-table",
    )
    return sec1, sec2


def render_section3_summary_html(s3: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Render Section 3 overview, by-cutoff, by-dataset, and failure-diagnosis blocks."""
    acc = s3["overall_accuracy"]
    overview = html_table(
        ["总览指标", "数值"],
        [
            [
                "计划题数 / 成功题数 / 失败 / 阻塞",
                f"{acc['planned_questions']} / {acc['succeeded_questions']} / "
                f"{acc['failed_questions']} / {acc['blocked_questions']}",
            ],
            [
                "总正确率（综合均分 / 已评题）",
                f"{fmt_pct(acc['overall_mean_score_percent'])}"
                f"（{fmt_num(acc['overall_mean_score'], digits=4)}）",
            ],
            [
                "总正确率（综合均分 / 全部计划题）",
                f"{fmt_pct(acc['overall_mean_score_planned_percent'])}"
                f"（{fmt_num(acc['overall_mean_score_planned'], digits=4)}）",
            ],
            [
                "对错题正确率（答对 / 对错题总数）",
                f"{acc['binary_correct']} / {acc['binary_total']}"
                f"（{fmt_pct(acc['binary_accuracy_percent'])}）",
            ],
            [
                "按点打分题均分（如 BEAM）",
                f"{fmt_num(acc['continuous_mean_score'], digits=4)}"
                f"（{acc['continuous_count']} 题）",
            ],
        ],
        table_class="kv-table",
    )
    cutoff_html = ""
    if len(acc.get("by_cutoff") or []) > 1:
        cutoff_html = "<h3>按检索深度汇总</h3>" + html_table(
            ["检索深度", "完成 / 计划", "综合均分（总正确率）", "对错题正确率", "按点打分均分"],
            [
                [
                    f"Top {r['top_k']}",
                    f"{r['succeeded_questions']}/{r['planned_questions']}",
                    fmt_pct(r["overall_mean_score_percent"]),
                    f"{r['binary_correct']}/{r['binary_total']}（{fmt_pct(r['binary_accuracy_percent'])}）",
                    fmt_num(r["continuous_mean_score"], digits=4),
                ]
                for r in acc["by_cutoff"]
            ],
            col_classes=["col-nowrap", "num", "num", "num", "num"],
        )
    ds_html = html_table(
        ["数据集", "评分指标", "完成 / 计划", "对错题通过", "均分"],
        [
            [
                r["dataset_name"],
                fmt_metric_name(r["metric_name"]),
                f"{r['succeeded_questions']}/{r['planned_questions']}",
                f"{r['binary_correct']}/{r['binary_total']}" if r["binary_total"] else "—",
                fmt_num(r["mean_score"], digits=4),
            ]
            for r in acc["by_dataset"]
        ],
        col_classes=["col-nowrap", "col-nowrap", "num", "num", "num"],
    )
    return overview, cutoff_html, ds_html, _render_diag_summary_html(s3)


def _render_diag_summary_html(s3: Mapping[str, Any]) -> str:
    diag_sum = as_dict(s3.get("failure_diagnosis_summary"))
    if not (diag_sum.get("failed_or_imperfect_count") or diag_sum.get("gold_annotated_count")):
        return ""
    pc_s = escape(str(s3["primary_cutoff"]))
    rec_pct = escape(fmt_pct(diag_sum.get("evidence_recall_at_k_percent")))
    full_hit = escape(str(diag_sum.get("gold_full_hit_count", 0)))
    ann_cnt = escape(str(diag_sum.get("gold_annotated_count", 0)))
    recall_note = (
        f"金标证据 Top {pc_s} 召回率：<strong>{rec_pct}</strong>"
        f"（完全命中 {full_hit}/{ann_cnt} 题）"
        if diag_sum.get("gold_annotated_count")
        else "当前样本集无金标证据标注"
    )
    diag_bar, diag_tbl = "", ""
    cats = diag_sum.get("by_category") or []
    if cats:
        tone_map = {"fail": "#ef4444", "warn": "#f59e0b", "neutral": "#64748b", "pass": "#10b981"}
        palette = ["#ef4444", "#f97316", "#f59e0b", "#8b5cf6", "#3b82f6", "#06b6d4", "#64748b"]
        diag_bar = render_stacked_bar_html(
            [
                {
                    "label": str(c.get("label") or c.get("code") or ""),
                    "value": int(c.get("count") or 0),
                    "color": palette[i % len(palette)]
                    if len(cats) > 1
                    else tone_map.get(failure_tone(str(c.get("code") or "")), "#ef4444"),
                }
                for i, c in enumerate(cats)
            ],
            title="错题根因占比分布",
            subtitle=(
                f"共 {diag_sum.get('failed_or_imperfect_count', 0)} 道未满分/错题"
                "（点击下方表格行可按错因筛选）"
            ),
        )
        cat_rows: list[str] = []
        for c in cats:
            qids = c["query_ids"]
            qid_html = ", ".join(f"<code>{escape(str(qid))}</code>" for qid in qids[:16])
            if len(qids) > 16:
                qid_html += f" 等共 {len(qids)} 题"
            cat_rows.append(
                f'<tr class="diag-sum-row" data-jump-diag="{escape(str(c["code"]))}" '
                'title="点击筛选该类错题">'
                f'<td class="col-nowrap">{diagnosis_badge_html(c)}</td>'
                f'<td class="num">{escape(str(c["count"]))}</td>'
                f'<td class="num">{escape(fmt_pct(c["share_percent"]))}</td>'
                f"<td>{qid_html}</td></tr>"
            )
        cat_trs = "".join(cat_rows)
        diag_tbl = (
            "<div class='scroll'><table><thead><tr>"
            '<th class="col-nowrap">错因类别（点击筛选）</th><th class="num">题数</th>'
            '<th class="num">占错题比例</th><th>涉及题目 ID</th></tr></thead>'
            f"<tbody>{cat_trs}</tbody></table></div>"
        )
    return (
        "<h3>错题根因分布</h3>"
        f"<p class='note'>主评 Top {escape(str(s3['primary_cutoff']))} 共 "
        f"{escape(str(diag_sum.get('failed_or_imperfect_count', 0)))} 道未满分/错题 · "
        f"{recall_note}</p>"
        f"{diag_bar}{diag_tbl}"
    )


__all__ = [
    "ConfigGroupLink",
    "config_display_name",
    "html_table",
    "render_kpi_cards_html",
    "render_section1_and_2_html",
    "render_section3_summary_html",
]
