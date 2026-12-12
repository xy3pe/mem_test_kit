"""Self-contained zero-CDN HTML renderer for the daily multi-subject summary report."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from mem_eval_workbench.reporting.assets import load_report_asset
from mem_eval_workbench.reporting.formatters import fmt_num, fmt_pct, is_strict_number
from mem_eval_workbench.reporting.migrations import normalize_daily_summary
from mem_eval_workbench.reporting.summary_builder import REPORT_HTML_NAME
from mem_eval_workbench.reporting.summary_html_tables import (
    render_group_diffs_html,
    render_group_tables_html,
    report_links_html,
    summary_html_table,
)
from mem_eval_workbench.reporting.theme import (
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_topbar_html,
)


def _render_group_history_html(hist_runs: Sequence[Mapping[str, Any]]) -> str:
    if not hist_runs:
        return ""
    rows = []
    for h in hist_runs:
        subj_txt = (
            f"{h.get('subject_name') or h.get('subject_id')} ({h.get('config_group')})"
            if h.get("config_group")
            else str(h.get("subject_name") or h["label"])
        )
        rows.append(
            [
                f"<code>{escape(str(h['run_dir']))}</code>",
                escape(subj_txt),
                f"<code>{escape(str(h['commit']))}</code>" if h.get("commit") else "—",
                f"<code>{escape(str(h['started_at']))}</code>" if h.get("started_at") else "—",
                escape(f"{h.get('succeeded_questions', 0)}/{h.get('planned_questions', 0)}"),
                escape(fmt_pct(h.get("overall_mean_score_percent"))),
                escape(fmt_num(h.get("llm_total_tokens"))),
                escape(fmt_num(h.get("total_wall_seconds"), digits=1)),
                f'<span class="badge flat">{escape(str(h.get("archive_reason") or "—"))}</span>',
                report_links_html(h),
            ]
        )
    tbl = summary_html_table(
        [
            "运行目录",
            "测试对象（配置组）",
            "代码版本",
            "开始时间",
            "完成\n题数",
            "总正确率",
            "LLM\nToken",
            "总耗时\n（秒）",
            "归档原因",
            "详细报告",
        ],
        rows,
        col_classes=[
            "col-sticky",
            "col-nowrap",
            "col-nowrap",
            "col-nowrap",
            "num",
            "num",
            "num",
            "num",
            "col-nowrap",
            "col-nowrap",
        ],
        table_class="wide-table",
    )
    return (
        f'<details class="history-details">'
        f"<summary>当日历史 / 未完成运行记录（共 {len(hist_runs)} 次，点击展开）</summary>"
        f"{tbl}</details>"
    )


def _render_group_section_html(group: Mapping[str, Any], g_idx: int, *, is_task_cmp: bool) -> str:
    sel_key = group["selection_key"]
    labels = group["subject_labels"]
    base_label = group["baseline_label"]
    overview, diffs = group["1_overview"], group["5_question_diffs"]
    complete_scored = [
        r
        for r in overview
        if r.get("is_complete") and is_strict_number(r.get("overall_mean_score_percent"))
    ]
    pool = complete_scored or [
        r for r in overview if is_strict_number(r.get("overall_mean_score_percent"))
    ]
    best_row = max(pool, key=lambda r: float(r["overall_mean_score_percent"]), default=None)
    base_row = next((r for r in overview if r["is_baseline"]), overview[0])
    best_title = "最高正确率" if is_task_cmp else "当日最高正确率"
    cards = [
        ("样本集", sel_key, f"共 {group['subject_count']} 个配置组参与对比"),
        ("基线总正确率", fmt_pct(base_row.get("overall_mean_score_percent")), base_label),
        (
            best_title,
            fmt_pct(best_row.get("overall_mean_score_percent")) if best_row else "—",
            best_row["label"] if best_row else "—",
        ),
        (
            "差异题 / 基线落后",
            f"{diffs['diff_count']} / {diffs['baseline_loss_count']}",
            f"共 {diffs['total_questions']} 题 · 基线领先 {diffs['baseline_win_count']} 题",
        ),
    ]
    cards_html = (
        '<div class="cards">'
        + "".join(
            f'<div class="card"><div class="label">{escape(lbl)}</div>'
            f'<div class="val">{escape(str(val))}</div>'
            f'<div class="sub">{escape(str(sub))}</div></div>'
            for lbl, val, sub in cards
        )
        + "</div>"
    )
    t1, t2_ds, t2_fam, t3, t4 = render_group_tables_html(group, labels, base_label)
    t5 = render_group_diffs_html(diffs, labels, base_label, g_idx)
    hist_html = _render_group_history_html(group.get("historical_runs") or ())
    overview_title = "任务总览对比" if is_task_cmp else "当日总览对比"
    diff_summary = (
        f"共 {diffs['total_questions']} 题：存在差异 {diffs['diff_count']} 题 · "
        f"基线落后 {diffs['baseline_loss_count']} 题 · "
        f"基线领先 {diffs['baseline_win_count']} 题 · "
        f"其他差异 {diffs['other_diff_count']} 题 · 基准：{escape(diffs['baseline_label'])}"
    )
    diff_note = (
        f"共 {diffs['total_questions']} 题：结果一致 {diffs['all_agree_count']} 题，"
        f"存在差异 {diffs['diff_count']} 题（基线落后 {diffs['baseline_loss_count']} 题 · "
        f"基线领先 {diffs['baseline_win_count']} 题 · "
        f"其他差异 {diffs['other_diff_count']} 题；基准：{escape(diffs['baseline_label'])}）"
    )
    return (
        f'\n<section id="g{g_idx}">\n'
        f"  <h2>样本集：{escape(sel_key)}</h2>\n"
        f"  {cards_html}\n"
        f'  <h3 id="g{g_idx}-s1">1. {overview_title}</h3>{t1}\n'
        f'  <h3 id="g{g_idx}-s2">2. 分数据集 &amp; 分题型得分矩阵</h3>\n'
        f"  <h4>按数据集对比</h4>{t2_ds}\n"
        f"  <h4>按题型对比</h4>{t2_fam}\n"
        f'  <h3 id="g{g_idx}-s3">3. 分阶段 Token 消耗与耗时对比</h3>{t3}\n'
        f'  <h3 id="g{g_idx}-s4">4. LLM 缓存与 Embedding 缓存命中率对比</h3>{t4}\n'
        f'  <h3 id="g{g_idx}-s5">5. 差异题聚焦</h3>\n'
        f'  <details id="g{g_idx}-s5-box" class="diff-collapse-box">\n'
        f"    <summary>展开差异题明细（{diff_summary}）</summary>\n"
        f'    <div style="margin-top:10px"><p class="note">{diff_note}</p>{t5}</div>\n'
        f"  </details>\n  {hist_html}\n</section>\n"
    )


def _render_task_links(
    doc: Mapping[str, Any], tasks: Sequence[Mapping[str, Any]], group_count: int
) -> str:
    if not tasks:
        return ""
    links = "".join(
        f'<p class="meta">{t["role"]}任务 · '
        f'<a href="/reports/{escape(t["id"])}/{REPORT_HTML_NAME}">'
        f"{escape(t['name'])} · <code>{escape(t['id'])}</code></a></p>"
        for t in tasks
    )
    cutoff_mismatch = bool(doc.get("compared_cutoff_mismatch"))
    if len(tasks) == 2 and not cutoff_mismatch:
        links += (
            f'<p class="meta"><a href="/diffs/{escape(tasks[0]["id"])}/{escape(tasks[1]["id"])}">'
            "切换至同题配对 Diff（根因迁移矩阵 + 配对时延门禁）↗</a></p>"
        )
    if cutoff_mismatch:
        links += (
            '<p class="note">两个任务的主评测 Top K 不同，'
            "以下分组展示各自指标（不直接做跨 Top K 逐题相减）。</p>"
        )
    elif group_count > 1:
        links += '<p class="note">两个任务的样本集不同，以下分组展示各自的指标。</p>'
    return links


def render_daily_summary_html(summary: Mapping[str, Any]) -> str:
    """Render the self-contained offline HTML daily multi-subject comparison report."""
    doc = normalize_daily_summary(summary)
    groups = doc.get("selection_groups") or []
    tasks = doc.get("compared_tasks") or []
    title = "任务报告对比" if tasks else "每日评测汇总报告"
    overview_title = "任务总览对比" if tasks else "当日总览对比"
    task_links = _render_task_links(doc, tasks, len(groups))

    if tasks:
        diff_lnk = (
            f' · <a href="/diffs/{escape(tasks[0]["id"])}/{escape(tasks[1]["id"])}">'
            "同题配对 Diff</a>"
            if len(tasks) == 2 and not doc.get("compared_cutoff_mismatch")
            else ""
        )
        footer_links = f'<a href="/#/tasks">返回任务管理</a>{diff_lnk}'
    else:
        footer_links = (
            '<a href="daily-summary.json">数据文件 (JSON)</a> · '
            '<a href="daily-summary.md">Markdown 版本</a> · '
            '<a href="daily-suite-index.md">当日报告目录</a>'
        )
    sections_html = [
        _render_group_section_html(g, i, is_task_cmp=bool(tasks))
        for i, g in enumerate(groups, start=1)
    ]
    if len(groups) == 1:
        nav_html = (
            f'  <nav><a href="#g1-s1">1. {overview_title}</a>'
            '<a href="#g1-s2">2. 分数据集与题型矩阵</a>'
            '<a href="#g1-s3">3. 分阶段 Token 与耗时</a>'
            '<a href="#g1-s4">4. 缓存命中率对比</a>'
            '<a href="#g1-s5">5. 差异题聚焦</a></nav>'
        )
    elif len(groups) > 1:
        nav_html = (
            "  <nav>"
            + "".join(
                f'<a href="#g{i}">样本集：{escape(g["selection_key"])}'
                f"（{g['subject_count']} 组）</a>"
                for i, g in enumerate(groups, start=1)
            )
            + "</nav>"
        )
    else:
        nav_html = ""
    skipped_banner = ""
    if doc.get("skipped_runs"):
        items = ", ".join(
            f"<code>{escape(str(it['run_dir']))}</code>（{escape(str(it['reason']))}）"
            for it in doc["skipped_runs"]
        )
        skipped_banner = (
            f'<div class="warn-banner">跳过 {len(doc["skipped_runs"])} 份损坏或不可读的报告：'
            f"{items}</div>"
        )
    body_content = skipped_banner + (
        "\n".join(sections_html)
        if sections_html
        else "<p class='note'>当日尚无可用的评测报告。</p>"
    )
    active_cnt, archived_cnt = doc["active_subject_runs"], doc["archived_subject_runs"]
    runs_meta = (
        f"主对比 {active_cnt} 份最新有效报告"
        f"（另归档同日历史/未完成 {archived_cnt} 份，共 {doc['total_subject_runs']} 份）"
        if archived_cnt
        else f"共 {doc['total_subject_runs']} 份评测报告"
    )
    breadcrumbs = (
        [("任务管理", "/#/tasks"), (title, None)]
        if tasks
        else [
            ("报告总目录", "../"),
            ("跨天趋势看板", "../daily-trend.html"),
            (f"当日汇总 · {doc['run_date']}", None),
        ]
    )
    topbar_html = render_topbar_html(
        breadcrumbs=breadcrumbs,
        badges=[
            (f"{active_cnt} 个对象", "info"),
            (f"{doc['selection_group_count']} 个样本集", "neutral"),
        ],
    )
    summary_js = (
        load_report_asset("table_rows.js")
        + "\n"
        + load_report_asset("comparison_rows.js")
        + "\n"
        + load_report_asset("daily_summary.js")
    )
    heading = "任务报告对比" if tasks else "多对象评测横向对比汇总"
    sha_short = escape(str(doc.get("summary_content_sha256", ""))[:12])
    return (
        f'<!doctype html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        f"<title>{title} · {escape(str(doc['run_date']))}</title>\n"
        f"{THEME_INIT_SCRIPT}\n<style>\n{REPORT_THEME_CSS}\n</style>\n</head>\n<body>\n"
        f'{topbar_html}\n<main>\n<header class="page-head">\n'
        f'  <div class="eyebrow">{title} · {escape(str(doc["run_date"]))}</div>\n'
        f"  <h1>{heading}</h1>\n  {task_links}\n"
        f'  <p class="meta">{escape(runs_meta)} · {doc["selection_group_count"]} 个样本集分组 · '
        f"生成时间 {escape(str(doc['generated_at']))}</p>\n{nav_html}\n</header>\n"
        f"{body_content}\n<footer>\n"
        f"  评测日期：{escape(str(doc['run_date']))} · "
        f"生成时间：{escape(str(doc['generated_at']))} · "
        f"校验码：{sha_short} ·\n  {footer_links}\n</footer>\n</main>\n"
        f"{THEME_TOGGLE_SCRIPT}\n<script>\n{summary_js}\n</script>\n</body></html>\n"
    )


__all__ = ["render_daily_summary_html"]
