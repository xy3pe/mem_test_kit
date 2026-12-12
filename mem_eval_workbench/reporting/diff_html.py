"""HTML renderer for paired two-run diff reports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import escape
from typing import Any

from mem_eval.metrics.failure_diagnosis import failure_tone
from mem_eval_workbench.reporting.assets import load_report_asset
from mem_eval_workbench.reporting.diff_html_parts import (
    render_html_cfg_diff,
    render_html_latency_section,
    render_html_question_row,
    render_html_unpaired,
)
from mem_eval_workbench.reporting.formatters import fmt_num, fmt_pct, is_finite_number
from mem_eval_workbench.reporting.theme import (
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    encode_table_rows,
    render_delta_bar_html,
    render_score_bar_html,
    render_stacked_bar_html,
    render_topbar_html,
)


@dataclass(frozen=True)
class DiffHtmlOptions:
    """Optional navigation and task-linking metadata for HTML diff rendering."""

    console_tasks: Sequence[Mapping[str, str]] | None = None
    back_href: str | None = None
    back_label: str | None = None
    comparison_href: str | None = None
    export_base_href: str | None = None


def _delta_cls(val: Any, *, lower_is_better: bool = False) -> str:
    if not is_finite_number(val):
        return "val-accent"
    num = float(val)
    if lower_is_better:
        return "val-pass" if num < -1e-6 else ("val-fail" if num > 1e-6 else "val-accent")
    return "val-pass" if num > 1e-6 else ("val-fail" if num < -1e-6 else "val-accent")


def _render_group_table_rows(rows: Sequence[Mapping[str, Any]], key: str, empty: str) -> str:
    html = "".join(
        f'<tr><td class="col-nowrap"><strong>{escape(str(r[key]))}</strong></td>'
        f'<td class="num">{r["paired_count"]}</td>'
        f'<td class="num">{render_score_bar_html(r["base_mean_score_percent"])}</td>'
        f'<td class="num">{render_score_bar_html(r["head_mean_score_percent"])}</td>'
        f'<td class="num">{render_delta_bar_html(r["delta_mean_score_percent"])}</td>'
        f'<td class="num"><span class="badge pass">+{r["improved"]}</span> '
        f'<span class="badge fail">-{r["regressed"]}</span></td></tr>'
        for r in rows
    )
    return html or f'<tr><td colspan="6" class="muted">{escape(empty)}</td></tr>'


def _render_nav_extras(opts: DiffHtmlOptions) -> tuple[str, str, list[tuple[str, str | None]]]:
    has_back = bool(opts.console_tasks or opts.back_href)
    task_links = ""
    if opts.console_tasks:
        parts = [
            f'<p class="meta">{escape(str(t.get("role") or ""))} · '
            f'<a href="{escape(str(t.get("report_href") or "#"))}">'
            f"{escape(str(t.get('name') or ''))}"
            + (f" · <code>{escape(str(t['id']))}</code>" if t.get("id") else "")
            + "</a></p>"
            for t in opts.console_tasks
        ]
        if opts.comparison_href:
            parts.append(
                f'<p class="meta"><a href="{escape(opts.comparison_href)}">'
                "切换至横向汇总对比（含全部阶段与缓存总表）↗</a></p>"
            )
        task_links = "".join(parts)
    breadcrumbs: list[tuple[str, str | None]] = (
        [(opts.back_label or "任务管理", opts.back_href or "/#/tasks"), ("同题配对 Diff", None)]
        if has_back
        else [("评测报告", None), ("同题配对 Diff", None)]
    )
    footer_parts: list[str] = []
    if has_back:
        lbl = escape(opts.back_label or "任务管理")
        footer_parts.append(f'<a href="{escape(opts.back_href or "/#/tasks")}">返回{lbl}</a>')
    if opts.comparison_href:
        footer_parts.append(f'<a href="{escape(opts.comparison_href)}">横向汇总对比</a>')
    if opts.export_base_href:
        exp = escape(opts.export_base_href.rstrip("/"))
        footer_parts.extend(
            [
                f'<a href="{exp}/daily_diff.json">数据文件 (JSON)</a>',
                f'<a href="{exp}/daily_diff.md">Markdown 版本</a>',
            ]
        )
    footer_extra = (
        (" <span>·</span> " + " <span>·</span> ".join(footer_parts)) if footer_parts else ""
    )
    return task_links, footer_extra, breadcrumbs


def _render_transition_rows(transitions: Sequence[Mapping[str, Any]]) -> str:
    dir_map = {"regressed": "退化", "improved": "修复", "shifted": "错因转移"}
    rows: list[str] = []
    for tr in transitions:
        direction = tr["direction"]
        dir_cls = (
            "fail"
            if direction == "regressed"
            else ("pass" if direction == "improved" else "neutral")
        )
        rows.append(
            f'<tr><td class="col-nowrap"><span class="badge {failure_tone(tr["from_code"])}">'
            f'{escape(tr["from_label"])}</span></td><td class="col-nowrap muted">→</td>'
            f'<td class="col-nowrap"><span class="badge {failure_tone(tr["to_code"])}">'
            f'{escape(tr["to_label"])}</span></td><td class="num"><strong>{tr["count"]}'
            f'</strong></td><td class="col-nowrap"><span class="badge {dir_cls}">'
            f"{escape(dir_map.get(direction, direction))}</span></td></tr>"
        )
    return "".join(rows) or '<tr><td colspan="5" class="muted">配对题目中无根因迁移。</td></tr>'


def render_daily_diff_html(
    diff_doc: Mapping[str, Any],
    *,
    options: DiffHtmlOptions | None = None,
    **kwargs: Any,
) -> str:
    """Render a paired diff document into self-contained HTML."""
    opts = options if options is not None else DiffHtmlOptions(**kwargs)
    base, head = diff_doc["base"], diff_doc["head"]
    ps, gate = diff_doc["paired_summary"], diff_doc["regression_gate"]
    cutoff_k = (diff_doc.get("cutoff") or {}).get("base", base.get("primary_cutoff", 50))
    rule_items = "".join(
        f"<li><strong>{escape(str(r['rule']))}</strong>：{escape(str(r['message']))}</li>"
        for r in gate["triggered_rules"]
    )
    banner_body = (
        f'<ul class="compact-list" style="margin-top:4px">{rule_items}</ul>'
        if rule_items
        else "<div>配对指标均在设定阈值范围内。</div>"
    )
    ds_rows = _render_group_table_rows(diff_doc["by_dataset"], "dataset_name", "无配对数据集")
    fam_rows = _render_group_table_rows(
        diff_doc.get("by_family") or (), "family_label", "无配对题型"
    )
    tr_rows = _render_transition_rows(diff_doc["root_cause_transitions"])
    mem_ids = (
        (
            str(opts.console_tasks[0].get("task_id") or ""),
            str(opts.console_tasks[1].get("task_id") or ""),
        )
        if opts.console_tasks and len(opts.console_tasks) >= 2
        else ("", "")
    )
    rows = []
    deferred = []
    for i, q in enumerate(diff_doc["questions"], start=1):
        markup = render_html_question_row(i, q, (base["label"], head["label"]), mem_ids)
        if i <= 25:
            rows.append(markup)
        else:
            search = f"{q['query_id']} {q['dataset_name']} {q['family_label']} {q['question']}"
            deferred.append(
                {
                    "html": markup,
                    "qid": q["query_id"],
                    "change": q["change"],
                    "ds": q["source_id"],
                    "search": search.lower(),
                }
            )
    q_rows_html = "".join(rows)
    extra_rows = encode_table_rows(deferred)
    task_links, footer_extra, breadcrumbs = _render_nav_extras(opts)
    topbar = render_topbar_html(
        breadcrumbs=breadcrumbs,
        badges=[
            ("PASS" if gate["passed"] else "REGRESSION", "pass" if gate["passed"] else "fail"),
            (f"Top {cutoff_k}", "info"),
            (f"配对 {ps['paired_count']} 题", "neutral"),
        ],
    )
    wall_d = diff_doc["cost_comparison"]["total_wall_seconds"]["delta"]
    tok_d = diff_doc["cost_comparison"]["llm_total_tokens"]["delta"]
    wall_txt = f"{float(wall_d):+.1f}" if is_finite_number(wall_d) else "—"
    tok_txt = f"{int(round(float(tok_d))):+,}" if is_finite_number(tok_d) else "—"
    lat_html = render_html_latency_section(diff_doc.get("latency_comparison") or {})
    changed_n = ps["regressed_count"] + ps["improved_count"]
    outcome_bar = render_stacked_bar_html(
        [
            {"label": "修复 (Improved)", "value": ps["improved_count"], "color": "var(--pass-bar)"},
            {
                "label": "持平 (Unchanged)",
                "value": ps["unchanged_count"],
                "color": "var(--line-strong)",
            },
            {
                "label": "退化 (Regressed)",
                "value": ps["regressed_count"],
                "color": "var(--fail-bar)",
            },
        ],
        title="配对题胜负分布",
        subtitle=f"共同配对 {ps['paired_count']} 题 · 净胜 {ps['net_wins']:+d} 题",
    )
    reeval_btn = (
        '<button type="button" class="chip" id="diff-reeval-btn" style="margin-left:auto" '
        'title="带着当前筛选出的题目 ID 跳转发起定向复测">用当前筛选题发起定向复测 →</button>'
        if (opts.console_tasks or opts.back_href)
        else ""
    )
    ds_opts = "".join(
        f'<option value="{escape(str(r["source_id"]))}">'
        f"{escape(str(r['dataset_name']))} ({r['paired_count']})</option>"
        for r in diff_doc["by_dataset"]
    )
    diff_js = (
        load_report_asset("table_rows.js")
        + "\n"
        + load_report_asset("comparison_rows.js")
        + "\n"
        + load_report_asset("daily_diff.js")
    )
    banner_cls = "banner pass" if gate["passed"] else "banner fail"
    banner_ttl = "回归门禁通过（PASS）" if gate["passed"] else "检测到指标退化（REGRESSION ALERT）"
    lat_nav = '<a href="#sec-lat">时延门禁对比</a>' if lat_html else ""
    sha_short = escape(str(diff_doc.get("diff_content_sha256", ""))[:12])
    return (
        '<!doctype html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        f"<title>同题配对 Diff · {escape(base['label'])} vs {escape(head['label'])}</title>\n"
        f"{THEME_INIT_SCRIPT}\n<style>\n{REPORT_THEME_CSS}\n</style>\n</head>\n<body>\n"
        f'{topbar}\n<main>\n<header class="page-head">\n'
        '  <div class="eyebrow">同题配对归因 Diff 报告</div>\n'
        f"  <h1>{escape(base['label'])} → {escape(head['label'])}</h1>\n"
        f"  {task_links}\n"
        f'  <p class="meta">Base：{escape(base["run_date"])} '
        f"(<code>{escape(base['commit'] or '—')}</code>) · "
        f"Head：{escape(head['run_date'])} (<code>{escape(head['commit'] or '—')}</code>) · "
        f"Top {escape(str(cutoff_k))} · 共同配对 {ps['paired_count']} 题"
        f"（Base 独有 {ps['unpaired_base_only_count']} · "
        f"Head 独有 {ps['unpaired_head_only_count']}）</p>\n"
        f"  <nav>{lat_nav}"
        '<a href="#sec-ds">1. 分数据集与题型</a>'
        '<a href="#sec-rc">2. 根因迁移矩阵</a>'
        '<a href="#sec-q">3. 逐题配对明细</a></nav>\n</header>\n'
        f'<div class="{banner_cls}"><strong>{banner_ttl}</strong>{banner_body}</div>\n'
        f"{render_html_cfg_diff(diff_doc.get('config_diff') or {})}\n"
        '<div class="cards">\n'
        '  <div class="card"><div class="label">配对综合均分变化</div>'
        f'<div class="val {_delta_cls(ps["delta_mean_score_percent"])}">'
        f"{escape(fmt_pct(ps['delta_mean_score_percent'], signed=True))}</div>"
        f'<div class="sub">{escape(fmt_pct(ps["base_mean_score_percent"]))} → '
        f"{escape(fmt_pct(ps['head_mean_score_percent']))}（{ps['paired_count']} 题）</div></div>\n"
        '  <div class="card"><div class="label">修复 / 退化题数</div>'
        f'<div class="val"><span style="color:var(--pass-ink)">+{ps["improved_count"]}</span> / '
        f'<span style="color:var(--fail-ink)">-{ps["regressed_count"]}</span></div>'
        f'<div class="sub">净胜 {ps["net_wins"]:+d} 题 · 持平 {ps["unchanged_count"]} 题'
        "</div></div>\n"
        '  <div class="card"><div class="label">总耗时变化（秒）</div>'
        f'<div class="val {_delta_cls(wall_d, lower_is_better=True)}">{escape(wall_txt)}</div>'
        f'<div class="sub">{escape(fmt_num(base["total_wall_seconds"], digits=1))} → '
        f"{escape(fmt_num(head['total_wall_seconds'], digits=1))}</div></div>\n"
        '  <div class="card"><div class="label">LLM Token 变化</div>'
        f'<div class="val {_delta_cls(tok_d, lower_is_better=True)}">{escape(tok_txt)}</div>'
        f'<div class="sub">{escape(fmt_num(base["llm_total_tokens"]))} → '
        f"{escape(fmt_num(head['llm_total_tokens']))}</div></div>\n</div>\n"
        f'{outcome_bar}\n<div id="sec-lat">{lat_html}</div>\n'
        '<h2 id="sec-ds">1. 分数据集与分题型配对对比</h2>\n'
        '<div class="scroll"><table><thead><tr><th class="col-nowrap">数据集</th>'
        '<th class="num">配对题数</th><th class="num">Base 均分</th><th class="num">Head 均分</th>'
        '<th class="num">净变化</th><th class="num">修复 / 退化</th></tr></thead>'
        f"<tbody>{ds_rows}</tbody></table></div>\n"
        '<div class="scroll" style="margin-top:12px"><table><thead><tr>'
        '<th class="col-nowrap">题型</th><th class="num">配对题数</th>'
        '<th class="num">Base 均分</th><th class="num">Head 均分</th><th class="num">净变化</th>'
        f'<th class="num">修复 / 退化</th></tr></thead><tbody>{fam_rows}</tbody></table></div>\n'
        '<h2 id="sec-rc">2. 根因迁移矩阵</h2>\n'
        '<div class="scroll"><table><thead><tr><th class="col-nowrap">Base 根因</th>'
        '<th class="col-nowrap">→</th><th class="col-nowrap">Head 根因</th>'
        '<th class="num">题数</th><th class="col-nowrap">方向</th></tr></thead>'
        f"<tbody>{tr_rows}</tbody></table></div>\n"
        '<h2 id="sec-q">3. 逐题配对明细（点击任意行展开对比）</h2>\n'
        '<details id="sec-q-box" class="diff-collapse-box">\n'
        f"  <summary>展开逐题配对明细（变化 {changed_n} 题 · 修复 +{ps['improved_count']} / "
        f"退化 -{ps['regressed_count']} · 共 {ps['paired_count']} 题）</summary>\n"
        '  <div style="margin-top:10px">\n    <div class="toolbar" id="diff-toolbar">\n'
        '      <button type="button" class="chip active" data-filter="changed">'
        f"仅变化题 ({changed_n})</button>\n"
        '      <button type="button" class="chip" data-filter="regressed">'
        f"仅退化 ({ps['regressed_count']})</button>\n"
        '      <button type="button" class="chip" data-filter="improved">'
        f"仅修复 ({ps['improved_count']})</button>\n"
        '      <button type="button" class="chip" data-filter="all">'
        f"全部配对题 ({ps['paired_count']})</button>\n"
        '      <select id="diff-ds" class="filter-select" aria-label="按数据集筛选">'
        f'<option value="">全部数据集</option>{ds_opts}</select>\n'
        '      <input id="diff-search" class="filter-input" type="search" '
        f'placeholder="搜索题目 ID 或题干…">\n      {reeval_btn}\n    </div>\n'
        '    <div class="scroll"><table id="diff-table"><thead><tr>'
        '<th class="col-nowrap">变化</th><th class="col-nowrap">题目 ID</th>'
        '<th class="col-nowrap">数据集</th><th class="col-nowrap">题型</th>'
        '<th class="col-nowrap">Base 结果与根因</th><th class="col-nowrap">Head 结果与根因</th>'
        f'<th class="num">分差</th></tr></thead><tbody>{q_rows_html}</tbody></table></div>\n'
        f'<script type="application/json" id="diff-table-index">{extra_rows}</script>'
        '    <div class="q-pager" id="diff-pager"><span id="diff-pager-info"></span>'
        '<div class="q-pager-controls"><label for="diff-page-size">每页</label>'
        '<select id="diff-page-size" class="filter-select" aria-label="每页显示条数">'
        '<option value="25" selected>25 条</option><option value="50">50 条</option>'
        '<option value="100">100 条</option><option value="0">全部</option></select>'
        '<button type="button" class="chip" id="diff-prev-page">上一页</button>'
        '<button type="button" class="chip" id="diff-next-page">下一页</button></div></div>\n'
        f"  </div>\n</details>\n{render_html_unpaired(diff_doc.get('unpaired') or {})}\n"
        f"<footer><span>生成时间：{escape(diff_doc['generated_at'])}</span><span>·</span>"
        f"<span>校验码：<code>{sha_short}</code></span>{footer_extra}</footer>\n</main>\n"
        f"{THEME_TOGGLE_SCRIPT}\n<script>\n{diff_js}\n</script>\n</body></html>\n"
    )
