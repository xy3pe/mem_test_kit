"""Per-question unified table and interactive filter toolbar HTML."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from mem_eval.metrics.failure_diagnosis import failure_tone
from mem_eval.metrics.latency_stats import compute_distribution, is_finite_number
from mem_eval_workbench.reporting.formatters import (
    as_dict,
    fmt_actual_logical,
    fmt_evidence_hit,
    fmt_metric_name,
    fmt_num,
    fmt_ret_cache_label,
    fmt_ret_cache_tag,
    fmt_task_family,
    row_ret_ms,
    row_user_e2e_s,
    tok_actual_val,
    tok_logical_val,
)
from mem_eval_workbench.reporting.html_question_detail import (
    diagnosis_badge_html,
    html_table_raw,
    render_question_detail_body_html,
    result_badge_html,
    status_badge_html,
)
from mem_eval_workbench.reporting.theme import encode_table_rows

_Q_HEADERS_BASE: tuple[tuple[str, str], ...] = (
    ("#", "num col-sticky-idx"),
    ("题目 ID", "col-sticky"),
    ("数据集", "col-nowrap"),
    ("题型", "col-nowrap v-col v-ov"),
    ("Top K", "num"),
    ("状态", "col-nowrap v-col v-ov"),
    ("得分", "num v-col v-ov"),
    ("结果", "col-nowrap"),
    ("检索耗时\n（ms）", "num v-col v-ov v-lat"),
    ("本地引擎\n（ms）", "num v-col v-lat"),
    ("检索冷暖", "col-nowrap v-col v-lat"),
    ("答案生成\n（秒）", "num v-col v-lat"),
    ("用户 E2E\n（秒）", "num v-col v-ov v-lat"),
    ("自动判分\n（秒）", "num v-col v-lat"),
    ("单题评测总计\n（秒）", "num v-col v-lat"),
    ("记忆构建\n（均摊，秒）", "num v-col v-lat"),
    ("同历史\n题数", "num v-col v-tok"),
    ("记忆构建均摊\n（实际 / 等效）", "num v-col v-tok"),
    ("记忆检索\n（实际 / 等效）", "num v-col v-tok"),
    ("答案生成\n（实际 / 等效）", "num v-col v-tok"),
    ("自动判分\n（实际 / 等效）", "num v-col v-tok"),
    ("单题查询 Token\n（实际 / 等效）", "num v-col v-ov v-tok"),
    ("单题均摊总 Token\n（实际 / 等效）", "num v-col v-ov v-tok"),
    ("均摊\nEmbedding", "num v-col v-tok"),
    ("召回\n条数", "num v-col v-ov"),
    ("证据\n命中", "col-nowrap v-col v-ov"),
    ("错因 / 详情", "col-nowrap"),
)


def _render_th(header: str, cls: str) -> str:
    cls_attr = f' class="{cls}"' if cls else ""
    label = "<br>".join(escape(part) for part in header.split("\n"))
    return f"<th{cls_attr}>{label}</th>"


def render_questions_table_section(
    report: Mapping[str, Any],
    tok_by_key: Mapping[tuple[str, str, int], Mapping[str, Any]],
    dur_by_key: Mapping[tuple[str, str, int], Mapping[str, Any]],
) -> str:
    """Render the interactive filter toolbar, unified question table, and pagination bar."""
    s1, s2 = report["1_test_subject"], report["2_config_group"]
    s3, s5 = report["3_question_results_and_accuracy"], report["5_question_duration_by_stage"]
    all_q_rows = s3["questions"]
    pc_int = int(s3.get("primary_cutoff") or 0)
    cutoffs = [int(c) for c in (s2.get("cutoffs") or ()) if str(c).isdigit()]
    multi = len(cutoffs) > 1
    primary_rows = (
        [r for r in all_q_rows if int(r.get("top_k", 0)) == pc_int] if multi else all_q_rows
    ) or all_q_rows

    lp_ret = as_dict(as_dict(s5.get("latency_profile")).get("retrieval"))
    slow_thr = as_dict(lp_ret.get("all_ms")).get("p95")
    if not is_finite_number(slow_thr):
        raw_vals = [row_ret_ms(dr) for dr in dur_by_key.values()]
        vals = [rm for rm in raw_vals if rm is not None]
        slow_thr = compute_distribution(vals, digits=1).get("p95") if vals else None

    toolbar_html = _render_toolbar_html(primary_rows, dur_by_key, cutoffs, pc_int, slow_thr)
    has_any_err = any(bool(r.get("error")) for r in all_q_rows)
    headers = list(_Q_HEADERS_BASE) + ([("错误", "col-err v-col v-ov")] if has_any_err else [])
    q_thead = "".join(_render_th(h, cls) for h, cls in headers)
    body_parts = [
        _render_question_row_pair(
            orig_pos,
            row,
            (
                tok_by_key.get((str(row["source_id"]), str(row["query_id"]), int(row["top_k"]))),
                dur_by_key.get((str(row["source_id"]), str(row["query_id"]), int(row["top_k"]))),
            ),
            (slow_thr, has_any_err, len(headers)),
        )
        for orig_pos, row in enumerate(all_q_rows)
    ]
    initial = "".join(item["row"] + item["detail"] for item in body_parts[:25])
    remaining = encode_table_rows(body_parts[25:])
    raw_run = str(s1.get("run_id") or "report")
    safe_slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_run).strip("_") or "report"
    subj_type = str(s1.get("subject_type") or s1.get("subject_id") or "agent_memory")
    pager_html = (
        '<div class="q-pager" id="q-pager"><span id="q-pager-info"></span>'
        '<div class="q-pager-controls"><label for="q-page-size">每页</label>'
        '<select id="q-page-size" class="filter-select" aria-label="每页显示条数">'
        '<option value="25" selected>25 条</option><option value="50">50 条</option>'
        '<option value="100">100 条</option><option value="0">全部</option></select>'
        '<button type="button" class="chip" id="q-prev-page">上一页</button>'
        '<button type="button" class="chip" id="q-next-page">下一页</button></div></div>'
    )
    return (
        f'{toolbar_html}<div class="scroll">'
        f'<table id="q-detail-table" class="wide-table" data-view="overview" '
        f'data-run-id="{escape(safe_slug)}" data-subject-type="{escape(subj_type)}">'
        f"<thead><tr>{q_thead}</tr></thead>"
        f"<tbody>{initial}</tbody></table></div>{pager_html}"
        f'<script type="application/json" id="q-remaining">{remaining}</script>'
    )


def _render_toolbar_html(
    primary_rows: Sequence[Mapping[str, Any]],
    dur_by_key: Mapping[tuple[str, str, int], Mapping[str, Any]],
    cutoffs: Sequence[int],
    pc_int: int,
    slow_thr: Any,
) -> str:
    multi = len(cutoffs) > 1
    failed_cnt = sum(
        1 for r in primary_rows if as_dict(r.get("diagnosis")).get("code") not in {"", "passed"}
    )
    slow_cnt = 0
    if is_finite_number(slow_thr) and float(slow_thr) > 0.0:
        for r in primary_rows:
            key = (str(r["source_id"]), str(r["query_id"]), int(r["top_k"]))
            rm = row_ret_ms(dur_by_key.get(key))
            if rm is not None and rm >= float(slow_thr):
                slow_cnt += 1
    diag_counts: Counter[str] = Counter()
    diag_labels: dict[str, str] = {}
    ds_labels: dict[str, str] = {}
    for r in primary_rows:
        ds_labels[str(r["source_id"])] = str(r["dataset_name"])
        d = as_dict(r.get("diagnosis"))
        c = str(d.get("code") or "")
        if c and c != "passed":
            diag_counts[c] += 1
            diag_labels[c] = str(d.get("label") or c)

    prefix = f"主 Top {pc_int} " if multi else ""
    chips = [
        f'<button type="button" class="chip active" data-filter-mode="all">'
        f"{prefix}全部 ({len(primary_rows)})</button>"
    ]
    if failed_cnt:
        chips.append(
            f'<button type="button" class="chip" data-filter-mode="failed">'
            f"仅看错题 ({failed_cnt})</button>"
        )
    if slow_cnt and is_finite_number(slow_thr):
        thr_s = escape(fmt_num(slow_thr, digits=0))
        chips.append(
            f'<button type="button" class="chip" data-filter-mode="slow">'
            f"仅看慢检索 &ge;{thr_s}ms ({slow_cnt})</button>"
        )
    for code, cnt in diag_counts.most_common():
        chips.append(
            f'<button type="button" class="chip" data-filter-diag="{escape(code)}">'
            f"{escape(diag_labels[code])} ({cnt})</button>"
        )
    topk_sel = ""
    if multi:
        opts = "".join(
            f'<option value="{c}"{" selected" if c == pc_int else ""}>'
            f"Top {c}{'（主评）' if c == pc_int else ''}</option>"
            for c in sorted(set(cutoffs))
        )
        topk_sel = (
            '<select id="q-topk-filter" class="filter-select" aria-label="按 Top K 筛选">'
            f'{opts}<option value="">全部 Top K</option></select>'
        )
    ds_sel = ""
    if len(ds_labels) > 1:
        opts = '<option value="">全部数据集</option>' + "".join(
            f'<option value="{escape(sid)}">{escape(dn)}</option>'
            for sid, dn in sorted(ds_labels.items())
        )
        ds_sel = (
            f'<select id="q-ds-filter" class="filter-select" aria-label="按数据集筛选">'
            f"{opts}</select>"
        )
    view_tabs = (
        '<div class="view-tabs" id="q-view-tabs" role="group" aria-label="表格列视图切换">'
        '<button type="button" class="view-tab active" data-view-set="overview" '
        'aria-pressed="true">总览</button>'
        '<button type="button" class="view-tab" data-view-set="latency" '
        'aria-pressed="false">详细耗时</button>'
        '<button type="button" class="view-tab" data-view-set="token" '
        'aria-pressed="false">详细 Token</button>'
        '<button type="button" class="view-tab" data-view-set="all" '
        'aria-pressed="false">全部列</button></div>'
    )
    sort_sel = (
        '<select id="q-sort" class="filter-select" aria-label="排序方式">'
        '<option value="default">排序：默认顺序</option>'
        '<option value="ret_desc">排序：检索最慢 ↓</option>'
        '<option value="local_ret_desc">排序：本地引擎最慢 ↓</option>'
        '<option value="e2e_desc">排序：用户 E2E 最慢 ↓</option>'
        '<option value="tok_logical_desc">排序：查询含缓存等效 Token 最多 ↓</option>'
        '<option value="tok_desc">排序：查询实际 Token 最多 ↓</option>'
        '<option value="alloc_tok_logical_desc">排序：均摊含缓存等效 Token 最多 ↓</option>'
        '<option value="alloc_tok_desc">排序：均摊实际 Token 最多 ↓</option>'
        '<option value="score_asc">排序：得分最低 ↑</option></select>'
    )
    expand_btn = (
        '<button type="button" class="chip ghost" data-bulk="expand">展开当前页错题</button>'
        if failed_cnt
        else ""
    )
    actions = (
        f'<span class="toolbar-actions">{expand_btn}'
        '<button type="button" class="chip ghost" data-bulk="collapse">全部收起</button>'
        '<button type="button" class="chip ghost" id="q-export-csv" '
        'title="导出当前筛选结果的全量耗时与 Token 字段 CSV">导出 CSV</button>'
        '<button type="button" class="chip ghost" id="q-reeval-targeted" hidden '
        'title="带着当前筛选出的题目 ID 跳转控制台发起定向复测">用当前筛选题发起定向复测 →</button>'
        "</span>"
    )
    return (
        f'<div class="q-toolbar" id="q-toolbar">{view_tabs}'
        f'<div class="chip-group">{"".join(chips)}</div>'
        f"{topk_sel}{ds_sel}{sort_sel}"
        '<input id="q-search" class="filter-input" type="search" '
        'placeholder="搜索题目 ID 或题干…" aria-label="搜索题目">'
        f"{actions}</div>"
        '<p class="note">提示：可切换「总览 / 详细耗时 / 详细 Token / 全部列」通览全部题目的'
        "分阶段耗时与含缓存等效 Token；点击任意行可就地展开题干、标准答案与召回证据；"
        "支持导出当前筛选结果为 CSV。</p>"
    )


def _stage_tok_cell(tok_row: Mapping[str, Any] | None, tok_st: Mapping[str, Any], key: str) -> str:
    if tok_row is None:
        return "—"
    return fmt_actual_logical(tok_actual_val(tok_st.get(key)), tok_logical_val(tok_st.get(key)))


def _render_question_row_pair(
    orig_pos: int,
    row: Mapping[str, Any],
    row_pair: tuple[Mapping[str, Any] | None, Mapping[str, Any] | None],
    opts: tuple[Any, bool, int],
) -> dict[str, Any]:
    tok_row, dur_row = row_pair
    slow_thr, has_any_err, col_count = opts
    dur_st = as_dict(as_dict(dur_row).get("stages_seconds"))
    tok_st = as_dict(as_dict(tok_row).get("stages"))
    ret_ms = row_ret_ms(dur_row)
    ret_loc = (
        float(dur_row["retrieval_local_ms"])
        if (dur_row and is_finite_number(dur_row.get("retrieval_local_ms")))
        else None
    )
    e2e_s = row_user_e2e_s(dur_row)
    q_tok = tok_actual_val(tok_row, "query_llm_total_tokens")
    q_tok_log = tok_logical_val(tok_row, "query_llm_logical_total_tokens", "query_llm_total_tokens")
    al_tok = tok_actual_val(tok_row, "allocated_llm_total_tokens")
    al_tok_log = tok_logical_val(
        tok_row, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"
    )
    score_val = float(row["score"]) if is_finite_number(row.get("score")) else -999.0
    is_slow = bool(
        is_finite_number(slow_thr)
        and float(slow_thr) > 0.0
        and ret_ms is not None
        and ret_ms >= float(slow_thr)
    )
    diag = as_dict(row.get("diagnosis"))
    diag_code = str(diag.get("code") or "")
    is_failed = bool(diag_code and diag_code != "passed")
    row_id = f"diag-row-{orig_pos + 1}"
    diag_lbl = str(diag.get("label") or (diag_code if is_failed else "通过"))
    tone = failure_tone(diag_code) if is_failed else "pass"
    diag_cell = (
        f'<button type="button" class="diag-toggle badge {tone}" data-target="{row_id}" '
        f'aria-expanded="false">{escape(diag_lbl)} <span class="caret">▾</span></button>'
    )
    search_val = (str(row["query_id"]) + " " + str(row.get("question", ""))).lower()
    row_cls = "q-row q-failed" if is_failed else "q-row"
    attributes = {
        "orig-idx": str(orig_pos),
        "qid": str(row["query_id"]),
        "topk": str(row["top_k"]),
        "diag": diag_code or "passed",
        "ds": str(row["source_id"]),
        "search": search_val,
        "failed": str(int(is_failed)),
        "slow": str(int(is_slow)),
        "ret-ms": f"{ret_ms if ret_ms is not None else -1:.2f}",
        "local-ret-ms": f"{ret_loc if ret_loc is not None else -1:.2f}",
        "e2e-s": f"{e2e_s if e2e_s is not None else -1:.4f}",
        "q-tok": f"{q_tok:.2f}",
        "q-tok-logical": f"{q_tok_log:.2f}",
        "alloc-tok": f"{al_tok:.2f}",
        "alloc-tok-logical": f"{al_tok_log:.2f}",
        "score": f"{score_val:.6f}",
        "target": row_id,
    }
    tr_attrs = f' class="{row_cls}"'
    if orig_pos < 25:
        tr_attrs += "".join(f' data-{key}="{escape(val)}"' for key, val in attributes.items())

    ret_tag = fmt_ret_cache_tag(as_dict(dur_row).get("retrieval_cache_state"))
    loc_tag = f"本地 {fmt_num(ret_loc, digits=1)}ms" if ret_loc is not None else ""
    ret_meta = [p for p in (ret_tag, loc_tag) if p]
    ret_plain = fmt_num(ret_ms, digits=1) if ret_ms is not None else "—"
    ret_cell = (
        (
            f'{ret_plain} <span class="muted only-ov">（{escape(" · ".join(ret_meta))}）</span>'
            if ret_meta
            else ret_plain
        )
        if ret_ms is not None
        else "—"
    )
    ret_lbl = fmt_ret_cache_label(as_dict(dur_row).get("retrieval_cache_state")) if dur_row else "—"
    q_tot_s = as_dict(dur_row).get("query_total_seconds")
    if q_tot_s is None:
        q_tot_s = dur_st.get("query_total")
    err_raw = str(row.get("error") or "").strip()
    err_td = (
        f'<td class="col-err v-col v-ov"><span class="err-clip" title="{escape(err_raw)}">'
        f"{escape(err_raw or '—')}</span></td>"
        if has_any_err
        else ""
    )
    fam_txt = escape(fmt_task_family(row["canonical_family"] or row["raw_family"]))
    metric_lbl = escape(fmt_metric_name(row["metric_name"]))
    res_badge = result_badge_html(
        row["result_label"], score=row.get("score"), status=row.get("status")
    )
    q_tok_txt = escape(fmt_actual_logical(q_tok, q_tok_log) if tok_row is not None else "—")
    al_tok_txt = escape(fmt_actual_logical(al_tok, al_tok_log) if tok_row is not None else "—")
    detail_html = render_question_detail_body_html(row, tok_row=tok_row, dur_row=dur_row)
    summary = (
        f"<tr{tr_attrs}>"
        f'<td class="num col-sticky-idx">{escape(str(row["index"]))}</td>'
        f'<td class="col-sticky"><code>{escape(str(row["query_id"]))}</code></td>'
        f'<td class="col-nowrap">{escape(str(row["dataset_name"]))}</td>'
        f'<td class="col-nowrap v-col v-ov">{fam_txt}</td>'
        f'<td class="num">{escape(str(row["top_k"]))}</td>'
        f'<td class="col-nowrap v-col v-ov">{status_badge_html(row["status"])}</td>'
        f'<td class="num v-col v-ov" title="评分指标：{metric_lbl}">'
        f"{escape(fmt_num(row['score'], digits=4))}</td>"
        f'<td class="col-nowrap">{res_badge}</td>'
        f'<td class="num col-nowrap v-col v-ov v-lat" data-csv="{escape(ret_plain)}">'
        f"{ret_cell}</td>"
        f'<td class="num v-col v-lat">{escape(fmt_num(ret_loc, digits=1))}</td>'
        f'<td class="col-nowrap v-col v-lat">{escape(ret_lbl)}</td>'
        f'<td class="num v-col v-lat">{escape(fmt_num(dur_st.get("answer"), digits=2))}</td>'
        f'<td class="num v-col v-ov v-lat">{escape(fmt_num(e2e_s, digits=2))}</td>'
        f'<td class="num v-col v-lat">{escape(fmt_num(dur_st.get("judge"), digits=2))}</td>'
        f'<td class="num v-col v-lat">{escape(fmt_num(q_tot_s, digits=2))}</td>'
        f'<td class="num v-col v-lat">'
        f"{escape(fmt_num(dur_st.get('history_build_allocated'), digits=2))}</td>"
        f'<td class="num v-col v-tok">'
        f"{escape(fmt_num(as_dict(tok_row).get('history_shared_by')))}</td>"
        f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">'
        f"{escape(_stage_tok_cell(tok_row, tok_st, 'history_build_allocated'))}</td>"
        f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">'
        f"{escape(_stage_tok_cell(tok_row, tok_st, 'retrieval'))}</td>"
        f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">'
        f"{escape(_stage_tok_cell(tok_row, tok_st, 'answer'))}</td>"
        f'<td class="num col-nowrap v-col v-tok" title="实际消耗 / 含缓存等效">'
        f"{escape(_stage_tok_cell(tok_row, tok_st, 'judge'))}</td>"
        f'<td class="num col-nowrap v-col v-ov v-tok" title="实际消耗 / 含缓存等效">'
        f"{q_tok_txt}</td>"
        f'<td class="num col-nowrap v-col v-ov v-tok" title="实际消耗 / 含缓存等效">'
        f"{al_tok_txt}</td>"
        f'<td class="num v-col v-tok">'
        f"{escape(fmt_num(as_dict(tok_row).get('allocated_embedding_tokens')))}</td>"
        f'<td class="num v-col v-ov">{escape(fmt_num(row["actual_k"]))}</td>'
        f'<td class="col-nowrap v-col v-ov">'
        f"{escape(fmt_evidence_hit(row.get('evidence_check')))}</td>"
        f'<td class="col-nowrap" data-csv="{escape(diag_lbl)}">{diag_cell}</td>'
        f"{err_td}</tr>"
    )
    detail = (
        f'<tr id="{row_id}" class="diag-row" hidden>'
        f'<td colspan="{col_count}">{detail_html}</td></tr>'
    )
    return {"attrs": attributes, "row": summary, "detail": detail}


__all__ = [
    "diagnosis_badge_html",
    "html_table_raw",
    "render_question_detail_body_html",
    "render_questions_table_section",
    "result_badge_html",
    "status_badge_html",
]
