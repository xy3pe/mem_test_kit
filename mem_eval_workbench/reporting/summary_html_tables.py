"""Table and question-diff HTML builders for daily multi-subject summary reports."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from mem_eval_workbench.reporting.formatters import (
    as_dict,
    context_already_has_timestamp,
    extract_final_answer,
    fmt_metric_name,
    fmt_num,
    fmt_pct,
    fmt_task_family,
    question_time_label,
    render_inline_bold_html,
    subject_th_html,
)
from mem_eval_workbench.reporting.summary_md import diff_category_label
from mem_eval_workbench.reporting.theme import encode_table_rows


def _cls_attr(col_classes: Sequence[str] | None, index: int) -> str:
    if col_classes and index < len(col_classes) and col_classes[index]:
        return f' class="{col_classes[index]}"'
    return ""


def summary_html_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    col_classes: Sequence[str] | None = None,
    table_class: str = "",
    raw_headers: bool = False,
) -> str:
    """Render a styled scrollable HTML table for daily summary sections."""
    if raw_headers:
        head = "".join(str(h) for h in headers)
    else:
        head = "".join(
            f"<th{_cls_attr(col_classes, i)}>"
            + "<br>".join(escape(part) for part in str(h).split("\n"))
            + "</th>"
            for i, h in enumerate(headers)
        )
    body_parts = [
        "<tr>"
        + "".join(f"<td{_cls_attr(col_classes, i)}>{cell}</td>" for i, cell in enumerate(row))
        + "</tr>"
        for row in rows
    ]
    tbl_cls = f' class="{table_class}"' if table_class else ""
    return (
        f'<div class="scroll"><table{tbl_cls}><thead><tr>{head}</tr></thead>'
        f"<tbody>{''.join(body_parts)}</tbody></table></div>"
    )


def delta_badge_html(val: float | None, *, is_baseline: bool = False) -> str:
    """Render a delta-vs-baseline or delta-vs-previous badge."""
    if is_baseline:
        return '<span class="badge base">基线</span>'
    if val is None:
        return "—"
    cls = "up" if val > 0 else ("down" if val < 0 else "flat")
    return f'<span class="badge {cls}">{escape(fmt_pct(val, signed=True))}</span>'


def report_links_html(row: Mapping[str, Any]) -> str:
    """Render HTML / MD / JSON anchor links for a subject report row."""
    specs = (("HTML", "report_html"), ("MD", "report_md"), ("JSON", "report_json"))
    links = [
        f'<a href="{escape(row[key])}" target="_blank" rel="noopener noreferrer">{tag}</a>'
        for tag, key in specs
        if row.get(key)
    ]
    return " · ".join(links) or "—"


def _outcome_badge_html(raw_res: str, raw_status: str, raw_score: Any) -> str:
    if raw_res == "对":
        return '<span class="badge up">对</span>'
    if raw_res == "错":
        return '<span class="badge down">错</span>'
    if raw_res in {"—", ""}:
        return "—"
    if raw_res.startswith("未完成(") or (raw_status and raw_status != "succeeded"):
        is_fail = (
            raw_status in {"failed", "blocked"} or "(failed)" in raw_res or "(blocked)" in raw_res
        )
        return f'<span class="badge {"down" if is_fail else "warn"}">{escape(raw_res)}</span>'
    num: float | None = None
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        num = float(raw_score)
    else:
        try:
            num = float(raw_res)
        except ValueError:
            num = None
    if num is not None and math.isfinite(num):
        formatted = escape(f"{num:.3f}")
        if num >= 1.0 - 1e-6:
            return f'<span class="badge up" title="连续评分满分">满分 {formatted}</span>'
        if num > 1e-6:
            return f'<span class="badge warn" title="连续评分部分得分">部分 {formatted}</span>'
        if num < -1e-6:
            return f'<span class="badge down" title="连续评分负相关/未通过">负分 {formatted}</span>'
        return f'<span class="badge down" title="连续评分零分">零分 {formatted}</span>'
    return f'<span class="badge flat">{escape(raw_res)}</span>'


def cell_result_with_diag_html(cell: Mapping[str, Any]) -> str:
    """Render one subject cell combining score badge and failure diagnosis."""
    raw_res = str(cell.get("result_label") or "—").strip()
    raw_status = str(cell.get("status") or "").strip()
    res_html = _outcome_badge_html(raw_res, raw_status, cell.get("score"))
    diag = as_dict(cell.get("diagnosis"))
    code, lbl = str(diag.get("code") or ""), str(diag.get("label") or "")
    if code and code != "passed" and lbl:
        cls = "down" if code in {"runtime_error", "extraction_loss", "retrieval_miss"} else "warn"
        return (
            f'<span class="cell-outcome">{res_html}'
            f'<span class="badge {cls}">{escape(lbl)}</span></span>'
        )
    return f'<span class="cell-outcome">{res_html}</span>'


def _render_diff_subject_card(lbl: str, cell: Mapping[str, Any], is_base: bool) -> str:
    diag = as_dict(cell.get("diagnosis"))
    base_tag = ' <span class="badge base">基线</span>' if is_base else ""
    ev_tag = (
        f' <span class="muted">证据命中：{escape(str(cell["evidence_hit"]))}</span>'
        if cell.get("evidence_hit")
        else ""
    )
    reason_html = (
        f"<div class='sub-reason'>{escape(str(diag.get('reason') or ''))}</div>"
        if diag.get("code") and diag.get("code") != "passed" and diag.get("reason")
        else ""
    )
    judge_html = (
        f"<div class='sub-meta'><strong>判分理由：</strong>"
        f"{escape(str(cell['judge_rationale']))}</div>"
        if cell.get("judge_rationale")
        else ""
    )
    err_html = (
        f"<div class='sub-meta'><strong>报错：</strong>"
        f"<code>{escape(str(cell['error']))}</code></div>"
        if cell.get("error")
        else ""
    )
    raw_ans = str(cell.get("model_answer") or "")
    final_ans, has_cot = extract_final_answer(raw_ans)
    if final_ans:
        ans_html = (
            f"<div class='final-ans'><strong>最终答案：</strong>"
            f"{render_inline_bold_html(final_ans)}</div>"
        )
        if has_cot:
            ans_html += (
                f"<details class='sub-details'>"
                f"<summary>展开完整作答推理（{len(raw_ans)} 字）</summary>"
                f"<pre class='ans' style='margin-top:6px'>{escape(raw_ans)}</pre></details>"
            )
    else:
        ans_html = "<div class='muted'>（无作答文本）</div>"
    ctx_li = ""
    if cell.get("top_contexts"):
        items: list[str] = []
        for c in cell["top_contexts"]:
            c_ts, c_content = str(c.get("timestamp") or ""), str(c.get("content") or "")
            ts_html = (
                f" <code>{escape(c_ts)}</code>"
                if c_ts and not context_already_has_timestamp(c_ts, c_content)
                else ""
            )
            is_gold = bool(c.get("is_gold"))
            gold_b = '<span class="badge up">★ 金标</span> ' if is_gold else ""
            li_cls = "gold-item" if is_gold else ""
            items.append(
                f'<li class="{li_cls}">{gold_b}<strong>#{escape(str(c.get("rank")))}</strong>'
                f"{ts_html} {escape(c_content)}</li>"
            )
        ctx_li = (
            "<details class='sub-details'>"
            f"<summary>关键召回片段（{len(cell['top_contexts'])} 条）</summary>"
            f"<ul class='ctx-list'>{''.join(items)}</ul></details>"
        )
    return (
        "<div class='cmp-card'><div class='cmp-head'>"
        f"<div class='cmp-title'><strong>{escape(lbl)}</strong>{base_tag}</div>"
        f"<div class='cmp-status'>{cell_result_with_diag_html(cell)}{ev_tag}</div>"
        f"</div>{reason_html}{judge_html}{err_html}{ans_html}{ctx_li}</div>"
    )


def _render_diff_detail_body_html(
    q: Mapping[str, Any], labels: Sequence[str], base_label: str
) -> str:
    q_time = (
        f' <span class="muted">（{question_time_label(str(q.get("source_id") or ""))}：'
        f"<code>{escape(str(q['question_time']))}</code>）</span>"
        if q.get("question_time")
        else ""
    )
    q_stem = escape(str(q.get("question") or q.get("question_preview") or "—"))
    meta_parts = [
        f"<div class='kv-row'><div class='kv-k'>题干</div>"
        f"<div class='kv-v'>{q_stem}{q_time}</div></div>"
    ]
    if q.get("reference_answers"):
        ref_str = escape(" / ".join(q["reference_answers"]))
        meta_parts.append(
            f"<div class='kv-row'><div class='kv-k'>标准答案</div>"
            f"<div class='kv-v'><strong>{ref_str}</strong></div></div>"
        )
    if q.get("rubric_items"):
        li = "".join(f"<li>{escape(str(r))}</li>" for r in q["rubric_items"])
        meta_parts.append(
            f"<div class='kv-row'><div class='kv-k'>评分要点</div>"
            f"<div class='kv-v'><ul class='compact-list'>{li}</ul></div></div>"
        )
    if q.get("gold_evidence"):
        gold_li = "".join(
            f"<li><code>{escape(str(g.get('event_id') or g.get('session_id') or '—'))}</code>"
            + (f" <code>{escape(str(g['timestamp']))}</code>" if g.get("timestamp") else "")
            + f"：{escape(str(g.get('text') or '—'))}</li>"
            for g in q["gold_evidence"]
        )
        meta_parts.append(
            f"<div class='kv-row'><div class='kv-k'>标准证据</div>"
            f"<div class='kv-v'><ul class='compact-list'>{gold_li}</ul></div></div>"
        )
    cards = [
        _render_diff_subject_card(lbl, as_dict(q["per_subject"].get(lbl)), lbl == base_label)
        for lbl in labels
    ]
    return (
        f'<div class="diag-body"><div class="kv-grid">{"".join(meta_parts)}</div>'
        f'<div class="cmp-grid">{"".join(cards)}</div></div>'
    )


def _stage_row_html(r: Mapping[str, Any]) -> list[str]:
    ls = as_dict(r.get("latency_summary"))
    qt = r["duration_by_stage_seconds"]["query_total"]
    qt_tail = qt["p95"] if qt.get("p95") is not None else qt["p90"]
    write_txt = (
        f"{fmt_num(ls.get('add_turn_p50_ms'), digits=1)} / "
        f"{fmt_num(ls.get('add_turn_p95_ms'), digits=1)}"
    )
    if ls.get("write_mode") == "async":
        write_txt += f" (异步均摊 {fmt_num(ls.get('add_effective_turn_ms'), digits=1)})"
    ret_txt = (
        f"{fmt_num(ls.get('retrieval_p50_ms'), digits=1)} / "
        f"{fmt_num(ls.get('retrieval_p95_ms'), digits=1)} "
        f"(本地 {fmt_num(ls.get('retrieval_local_p95_ms'), digits=1)})"
    )
    e2e_txt = (
        f"{fmt_num(ls.get('user_e2e_p50_s'), digits=2)} / "
        f"{fmt_num(ls.get('user_e2e_p95_s'), digits=2)}"
    )
    tok = r["tokens_by_stage"]
    return [
        escape(r["label"]),
        escape(fmt_num(tok["history_build"]["total_tokens"])),
        escape(fmt_num(tok["retrieval"]["total_tokens"])),
        escape(fmt_num(tok["answer"]["total_tokens"])),
        escape(fmt_num(tok["judge"]["total_tokens"])),
        escape(f"{fmt_num(r['all_llm_total_tokens'])} / {fmt_num(r['all_llm_logical_tokens'])}"),
        escape(fmt_num(r["all_embedding_tokens"])),
        escape(fmt_num(r["run_wall_seconds"], digits=1)),
        escape(write_txt),
        escape(ret_txt),
        escape(e2e_txt),
        escape(fmt_num(r["duration_by_stage_seconds"]["history_build"]["mean"], digits=2)),
        escape(f"{fmt_num(qt['p50'], digits=2)} / {fmt_num(qt_tail, digits=2)}"),
    ]


def render_group_tables_html(
    group: Mapping[str, Any], labels: Sequence[str], base_label: str
) -> tuple[str, str, str, str, str]:
    """Render sections 1-4 comparison tables for a selection group."""
    t1 = summary_html_table(
        [
            "测试对象（配置组）",
            "类型",
            "代码版本",
            "完成\n题数",
            "总正确率",
            "较基线",
            "较上次",
            "对错题\n正确率",
            "按点打分\n均分",
            "LLM\nToken",
            "Embedding\nToken",
            "总耗时\n（秒）",
            "LLM\n缓存",
            "Embedding\n缓存",
            "详细报告",
        ],
        [
            [
                f"<strong>{escape(r['label'])}</strong>"
                if r["is_baseline"]
                else escape(r["label"]),
                "自研" if r["subject_type"] == "agent_memory" else "竞品",
                f"<code>{escape(r['commit'])}</code>" if r["commit"] else "—",
                escape(f"{r.get('succeeded_questions', 0)}/{r.get('planned_questions', 0)}"),
                escape(fmt_pct(r.get("overall_mean_score_percent"))),
                delta_badge_html(r.get("delta_vs_baseline_percent"), is_baseline=r["is_baseline"]),
                delta_badge_html(r.get("delta_vs_prev_percent")),
                escape(
                    f"{r['binary_correct']}/{r['binary_total']}（{fmt_pct(r.get('binary_accuracy_percent'))}）"
                    if r.get("binary_total")
                    else "—"
                ),
                escape(fmt_num(r.get("continuous_mean_score"), digits=4)),
                escape(fmt_num(r.get("llm_total_tokens"))),
                escape(fmt_num(r.get("embedding_total_tokens"))),
                escape(fmt_num(r.get("total_wall_seconds"), digits=1)),
                escape(fmt_pct(r.get("llm_cache_hit_rate_percent"))),
                escape(fmt_pct(r.get("embedding_cache_hit_rate_percent"))),
                report_links_html(r),
            ]
            for r in group["1_overview"]
        ],
        col_classes=[
            "col-sticky",
            "col-nowrap",
            "col-nowrap",
            *("num" for _ in range(11)),
            "col-nowrap",
        ],
        table_class="wide-table",
    )
    acc_m = group["2_accuracy_matrix"]
    t2_ds = summary_html_table(
        [
            '<th class="col-nowrap">数据集</th>',
            '<th class="col-nowrap">评分指标</th>',
            *(subject_th_html(lbl, extra_class="num") for lbl in labels),
        ],
        [
            [
                escape(ds["dataset_name"]),
                escape(fmt_metric_name(ds["metric_name"])),
                *[
                    escape(fmt_pct(ds["per_subject"][lbl].get("mean_score_percent")))
                    + (
                        " "
                        + delta_badge_html(ds["per_subject"][lbl].get("delta_vs_baseline_percent"))
                        if lbl != base_label
                        and ds["per_subject"][lbl].get("delta_vs_baseline_percent") is not None
                        else ""
                    )
                    for lbl in labels
                ],
            ]
            for ds in acc_m["by_dataset"]
        ],
        col_classes=["col-nowrap", "col-nowrap", *("num" for _ in labels)],
        raw_headers=True,
    )
    t2_fam = summary_html_table(
        [
            '<th class="col-nowrap">题型</th>',
            '<th class="num">题数</th>',
            *(subject_th_html(lbl, extra_class="num") for lbl in labels),
        ],
        [
            [
                escape(fmt_task_family(f["canonical_family"])),
                escape(str(f["question_count"])),
                *(
                    escape(fmt_pct(f["per_subject"][lbl].get("mean_score_percent")))
                    for lbl in labels
                ),
            ]
            for f in acc_m["by_family"]
        ],
        col_classes=["col-nowrap", "num", *("num" for _ in labels)],
        raw_headers=True,
    )
    t3 = summary_html_table(
        [
            "测试对象（配置组）",
            "记忆构建\nToken",
            "记忆检索\nToken",
            "答案生成\nToken",
            "自动判分\nToken",
            "LLM Token\n（实际 / 等效）",
            "Embedding\nToken",
            "整轮耗时\n（秒）",
            "写入 P50/P95\n（ms/turn）",
            "检索 P50/P95\n（ms · 本地P95）",
            "用户 E2E\nP50/P95（秒）",
            "记忆构建\n均值（秒）",
            "单题评测\nP50/P95（秒）",
        ],
        [_stage_row_html(r) for r in group["3_stage_cost_and_duration"]],
        col_classes=["col-sticky", *("num" for _ in range(12))],
        table_class="wide-table",
    )
    t4 = summary_html_table(
        [
            "测试对象（配置组）",
            "LLM 命中 / 查询",
            "LLM 命中率",
            "LLM 节省 Token",
            "Embedding\n命中 / 查询（条）",
            "Embedding\n按条命中率",
            "Embedding\n整批命中率",
        ],
        [
            [
                escape(r["label"]),
                escape(f"{fmt_num(r['llm_hits'])} / {fmt_num(r['llm_lookups'])}"),
                escape(fmt_pct(r["llm_hit_rate_percent"])),
                escape(fmt_num(r["llm_saved_tokens"])),
                escape(f"{fmt_num(r['embed_item_hits'])} / {fmt_num(r['embed_item_lookups'])}"),
                escape(fmt_pct(r["embed_item_hit_rate_percent"])),
                escape(fmt_pct(r["embed_batch_full_hit_rate_percent"])),
            ]
            for r in group["4_cache_comparison"]
        ],
        col_classes=["col-sticky", *("num" for _ in range(6))],
        table_class="wide-table",
    )
    return t1, t2_ds, t2_fam, t3, t4


def render_group_diffs_html(
    diffs: Mapping[str, Any], labels: Sequence[str], base_label: str, g_idx: int
) -> str:
    """Render Section 5 expandable question-diff table for one selection group."""
    if not diffs["questions"]:
        return (
            "<p class='note'>当前分组内各测试对象在全部题目上的结果完全一致"
            "（或仅含 1 个测试对象）。</p>"
        )
    diff_thead = '<th class="col-cat">类别</th><th class="col-qinfo">题目信息</th>' + "".join(
        subject_th_html(lbl) for lbl in labels
    )
    chips = [
        f'<button type="button" class="chip active" data-diff-cat="">'
        f"全部差异题 ({len(diffs['questions'])})</button>"
    ]
    cat_counts = (
        ("baseline_loss", diffs["baseline_loss_count"]),
        ("baseline_win", diffs["baseline_win_count"]),
        ("other_diff", diffs["other_diff_count"]),
    )
    for ck, cnt in cat_counts:
        if cnt:
            chips.append(
                f'<button type="button" class="chip" data-diff-cat="{ck}">'
                f"{escape(diff_category_label(ck))} ({cnt})</button>"
            )
    toolbar = (
        f'<div class="q-toolbar" data-diff-toolbar="diff-table-{g_idx}">'
        f'<div class="chip-group">{"".join(chips)}</div>'
        f'<input class="filter-input" data-diff-search="diff-table-{g_idx}" type="search" '
        'placeholder="搜索题目 ID 或题干…" aria-label="搜索差异题">'
        '<span class="toolbar-actions">'
        '<button type="button" class="chip ghost" data-diff-bulk="expand">展开可见差异题</button>'
        '<button type="button" class="chip ghost" data-diff-bulk="collapse">全部收起</button>'
        "</span></div>"
        '<p class="note">提示：点击任意差异题行，即可直接在当前行下方展开各测试对象的最终答案、'
        "根因判定与关键召回对照。</p>"
    )
    rows: list[str] = []
    deferred = []
    col_count = 2 + len(labels)
    for q_idx, q in enumerate(diffs["questions"], start=1):
        cat = str(q["category"])
        cls = "down" if cat == "baseline_loss" else ("up" if cat == "baseline_win" else "flat")
        row_id = f"diff-row-g{g_idx}-{q_idx}"
        q_full = str(q.get("question") or q.get("question_preview") or "—").strip()
        fam_lbl = fmt_task_family(q["canonical_family"])
        search = f"{q['query_id']} {q['dataset_name']} {fam_lbl} {q_full}".lower()
        q_info = (
            f'<div class="q-meta-line"><code>{escape(str(q["query_id"]))}</code>'
            f'<span class="q-tag">{escape(str(q["dataset_name"]))}</span>'
            f'<span class="q-tag">{escape(fam_lbl)}</span></div>'
            f'<div class="q-text-preview" title="{escape(q_full)}">{escape(q_full)}</div>'
        )
        sub_tds = "".join(
            f'<td class="col-subj-cell">{cell_result_with_diag_html(q["per_subject"][lbl])}</td>'
            for lbl in labels
        )
        detail = _render_diff_detail_body_html(q, labels, base_label)
        rows.append(
            f'<tr class="diff-row" data-cat="{escape(cat)}" data-search="{escape(search)}" '
            f'data-target="{row_id}">'
            f'<td class="col-cat"><button type="button" class="diag-toggle badge {cls}" '
            f'data-target="{row_id}" aria-expanded="false">'
            f'{escape(diff_category_label(cat))} <span class="caret">▾</span></button></td>'
            f'<td class="col-qinfo">{q_info}</td>{sub_tds}</tr>'
            f'<tr id="{row_id}" class="diag-row" hidden>'
            f'<td colspan="{col_count}">{detail}</td></tr>'
        )
        if q_idx > 25:
            deferred.append({"html": rows.pop(), "cat": cat, "search": search})
    extra_rows = encode_table_rows(deferred)
    return (
        f'<script type="application/json" id="diff-table-{g_idx}-index">{extra_rows}</script>'
        f'{toolbar}<div class="scroll"><table id="diff-table-{g_idx}" class="diff-table">'
        f"<thead><tr>{diff_thead}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )
