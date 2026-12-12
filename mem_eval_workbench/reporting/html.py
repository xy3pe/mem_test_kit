"""Self-contained zero-CDN HTML renderer for the 6-section daily evaluation report."""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any

from mem_eval_workbench.reporting.assets import load_report_asset
from mem_eval_workbench.reporting.formatters import as_dict, fmt_num, format_code_source_label
from mem_eval_workbench.reporting.html_questions import render_questions_table_section
from mem_eval_workbench.reporting.html_sections import (
    render_kpi_cards_html,
    render_section1_and_2_html,
    render_section3_summary_html,
)
from mem_eval_workbench.reporting.html_sections_perf import (
    render_section4_html,
    render_section5_html,
    render_section6_html,
)
from mem_eval_workbench.reporting.migrations import normalize_daily_report
from mem_eval_workbench.reporting.theme import (
    DAILY_QUESTION_LAYOUT,
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_topbar_html,
)


def render_daily_report_html(report: Mapping[str, Any]) -> str:
    """Render the self-contained 6-section HTML daily evaluation report."""
    doc = normalize_daily_report(report)
    s1, s2 = doc["1_test_subject"], doc["2_config_group"]
    s3, s4 = doc["3_question_results_and_accuracy"], doc["4_question_token_usage_by_stage"]
    s5, s6 = doc["5_question_duration_by_stage"], doc["6_cache_hit_rate_stats"]
    sel = as_dict(s1.get("selection"))

    pc_int = int(s3.get("primary_cutoff") or 0)
    cutoffs = [int(c) for c in (s2.get("cutoffs") or ()) if str(c).isdigit()]
    multi = len(cutoffs) > 1
    tok_by_key = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s4.get("questions") or ())
        if isinstance(r, Mapping)
    }
    dur_by_key = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s5.get("questions") or ())
        if isinstance(r, Mapping)
    }

    cards_html = render_kpi_cards_html(doc)
    sec1, sec2 = render_section1_and_2_html(doc)
    sec3_ov, sec3_cutoff, sec3_ds, sec3_diag = render_section3_summary_html(s3)
    sec3_q = render_questions_table_section(doc, tok_by_key, dur_by_key)
    sec4_sum, sec4_q = render_section4_html(s4, pc_int, multi)
    sec5_prof, sec5_sum, sec5_q = render_section5_html(s5, pc_int, multi)
    sec6_sum, sec6_stage, sec6_phase = render_section6_html(s6)

    code_badge, code_meta = format_code_source_label(s1)
    top_badges: list[tuple[str, str]] = [(f"Top {s3['primary_cutoff']}", "info")]
    if code_badge:
        top_badges.append((code_badge, "neutral"))
    if s1.get("commit"):
        top_badges.append((str(s1["commit"])[:8], "neutral"))
    if s1.get("completion_reason") == "time_boxed":
        top_badges.append(("8h 兜底截断", "warn"))

    parents: list[tuple[str, str | None]] = [
        ("报告总目录", "../../"),
        ("跨天趋势看板", "../../daily-trend.html"),
        ("当日汇总", "../daily-summary.html"),
    ]
    if s2["config_group"] == "console" or s2.get("description") == "本地任务控制台":
        parents = [("任务管理", "/#/tasks")]
    topbar_html = render_topbar_html(
        breadcrumbs=[*parents, (f"{s1['subject_name']} ({s2['config_group']})", None)],
        badges=top_badges,
    )
    meta_parts = ([f"代码来源：{code_meta}"] if code_meta else []) + [
        f"样本集：{sel.get('selection_key') or '—'}",
        f"共 {sel.get('dataset_count', 0)} 个数据集 / {sel.get('question_count', 0)} 题",
        f"整轮耗时 {fmt_num(s1.get('total_wall_seconds'), digits=2)} 秒",
        f"生成时间 {doc['generated_at']}",
    ]
    report_js = load_report_asset("table_rows.js") + "\n" + load_report_asset("daily_report.js")
    console_js = load_report_asset("daily_report_console.js")
    label = {"daily": "工作日日评", "weekly_locomo": "LoCoMo 周评"}.get(
        str(s1.get("routine_plan") or doc.get("routine_plan") or ""),
        "对比实验" if s1.get("trigger_source") == "profile_suite" else "评测报告",
    )
    page_title = (
        f"{label} · {escape(s1['subject_name'])}（{escape(s2['config_group'])}）"
        f"· {escape(s1['run_date'])}"
    )
    sha_short = escape(str(doc.get("report_content_sha256", ""))[:12])
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{page_title}</title>
{THEME_INIT_SCRIPT}
<style>
{REPORT_THEME_CSS}
main > details {{ border-bottom: 1px solid var(--line); }}
main > details > summary {{ cursor:pointer; font-size:15px; font-weight:600; padding:10px 0; }}
main > details:target {{ scroll-margin-top:80px; }}
</style>
{DAILY_QUESTION_LAYOUT}
</head>
<body>
{topbar_html}
<main>
<header class="page-head">
  <div class="eyebrow">{label} · {escape(s1["run_date"])}</div>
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
<details id="s1"><summary>1. 测试对象</summary>{sec1}</details>
<details id="s2"><summary>2. 配置组</summary>{sec2}</details>
<section id="s3"><h2>3. 每道题的结果与总正确率（主评 Top {s3["primary_cutoff"]}）</h2>
  <h3>总览指标</h3>{sec3_ov}
  {sec3_cutoff}
  <h3>按数据集评分汇总</h3>{sec3_ds}
  {sec3_diag}
  <h3>每道题统一明细（结果 + 耗时 + Token）</h3>{sec3_q}
</section>
<section id="s4"><h2>4. 每道题的 Token 消耗（分阶段）</h2>
  <p class="note">{escape(s4["accounting_note"])}</p>
  <h3>分阶段 Token 汇总</h3>{sec4_sum}
  {sec4_q}
</section>
<section id="s5"><h2>5. 每道题的执行时间（分阶段）</h2>
  <p class="note">{escape(s5["accounting_note"])}</p>
  {sec5_prof}
  <h3>分阶段耗时统计（秒）</h3>{sec5_sum}
  {sec5_q}
</section>
<section id="s6"><h2>6. LLM 缓存与 Embedding 缓存命中率统计</h2>
  {sec6_sum}
  <h3>LLM 缓存分阶段统计</h3>{sec6_stage}
  <h3>按执行阶段统计（LLM + Embedding）</h3>{sec6_phase}
</section>
<footer>
  评测日期：{escape(s1["run_date"])} · 生成时间：{escape(doc["generated_at"])} ·
  校验码：{sha_short} ·
  <a href="daily_eval_report.json">数据文件 (JSON)</a> ·
  <a href="daily_eval_report.md">Markdown 版本</a>
</footer>
</main>
{THEME_TOGGLE_SCRIPT}
<script>
{report_js}
</script>
<script>
{console_js}
</script>
</body></html>
"""


__all__ = ["render_daily_report_html"]
