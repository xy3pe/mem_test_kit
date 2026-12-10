"""Badge helpers and expandable per-question detail body HTML."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from mem_eval.metrics.failure_diagnosis import failure_tone
from mem_eval.metrics.latency_stats import is_finite_number
from mem_eval_workbench.reporting.formatters import (
    as_dict,
    extract_final_answer,
    fmt_actual_logical,
    fmt_num,
    fmt_question_status,
    fmt_ret_cache_label,
    question_time_label,
    render_inline_bold_html,
    row_ret_ms,
    row_user_e2e_s,
    texts_identical_ignoring_ws,
    tok_actual_val,
    tok_logical_val,
)


def html_table_raw(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Render an HTML table whose cell values are already trusted HTML fragments."""
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return (
        f'<div class="scroll"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def status_badge_html(status: Any) -> str:
    """Render a status pill badge."""
    raw = str(status or "").strip()
    cls = "pass" if raw == "succeeded" else ("fail" if raw in {"failed", "blocked"} else "neutral")
    return f'<span class="badge {cls}">{escape(fmt_question_status(raw))}</span>'


def _coerce_score_float(score: Any, text: str) -> float | None:
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        return float(score)
    try:
        return float(text)
    except ValueError:
        return None


def _continuous_score_badge(num: float, raw_text: str) -> str:
    if not math.isfinite(num):
        return f'<span class="badge fail" title="异常分值">{escape(raw_text)}</span>'
    formatted = escape(f"{num:.3f}")
    if num >= 1.0 - 1e-6:
        return (
            f'<span class="badge pass" title="连续评分满分（{formatted}）">满分 {formatted}</span>'
        )
    if num > 1e-6:
        return (
            f'<span class="badge warn" title="连续评分部分得分（{formatted}）">'
            f"部分 {formatted}</span>"
        )
    if num < -1e-6:
        return (
            f'<span class="badge fail" title="连续评分负相关/未通过（{formatted}）">'
            f"负分 {formatted}</span>"
        )
    return f'<span class="badge fail" title="连续评分零分（{formatted}）">零分 {formatted}</span>'


def result_badge_html(label: Any, *, score: Any = None, status: Any = None) -> str:
    """Render a semantic result badge for binary, continuous, or failed questions."""
    text = str(label or "—").strip()
    if text == "对":
        return '<span class="badge pass">对</span>'
    if text == "错":
        return '<span class="badge fail">错</span>'
    if text in {"—", ""}:
        return "—"
    raw_status = str(status or "").strip()
    if text.startswith("未完成(") or (raw_status and raw_status != "succeeded"):
        is_fail = raw_status in {"failed", "blocked"} or "(failed)" in text or "(blocked)" in text
        tone = "fail" if is_fail else "warn"
        return f'<span class="badge {tone}">{escape(text)}</span>'
    num = _coerce_score_float(score, text)
    if num is not None:
        return _continuous_score_badge(num, text)
    return f'<span class="badge neutral">{escape(text)}</span>'


def diagnosis_badge_html(diag: Mapping[str, Any] | None) -> str:
    """Render a failure diagnosis badge."""
    if not isinstance(diag, Mapping) or not diag.get("code"):
        return "—"
    code = str(diag["code"])
    label = str(diag.get("label") or code)
    return f'<span class="badge {failure_tone(code)}">{escape(label)}</span>'


def _render_perf_strip(tok_row: Mapping[str, Any] | None, dur_row: Mapping[str, Any] | None) -> str:
    perf_rows: list[str] = []
    if isinstance(dur_row, Mapping):
        st = as_dict(dur_row.get("stages_seconds"))
        ret_ms = row_ret_ms(dur_row)
        loc_ms = dur_row.get("retrieval_local_ms")
        ret_extra = [fmt_ret_cache_label(dur_row.get("retrieval_cache_state"))]
        if is_finite_number(loc_ms):
            ret_extra.append(f"本地引擎 {fmt_num(loc_ms, digits=1)} ms")
        q_tot = dur_row.get("query_total_seconds")
        if q_tot is None:
            q_tot = st.get("query_total")
        shared_by = escape(str(dur_row.get("history_shared_by", 1)))
        dur_items = [
            '<span class="q-perf-label">耗时</span>',
            f"<span>检索耗时 <strong>{fmt_num(ret_ms, digits=1)} ms</strong>"
            f"{escape('（' + ' · '.join(ret_extra) + '）')}</span>",
            f"<span>答案生成 <strong>{fmt_num(st.get('answer'), digits=2)} s</strong></span>",
            f"<span>用户 E2E <strong>"
            f"{fmt_num(row_user_e2e_s(dur_row), digits=2)} s</strong></span>",
            f"<span>自动判分 <strong>{fmt_num(st.get('judge'), digits=2)} s</strong></span>",
            f"<span>单题评测总计 <strong>{fmt_num(q_tot, digits=2)} s</strong></span>",
            f"<span>记忆构建均摊 <strong>"
            f"{fmt_num(st.get('history_build_allocated'), digits=2)} s</strong>"
            f"（原始 {fmt_num(st.get('history_build_raw'), digits=2)} s / "
            f"{shared_by} 题共享）</span>",
        ]
        perf_rows.append(f'<div class="q-perf-row">{"".join(dur_items)}</div>')
    if isinstance(tok_row, Mapping):
        tst = as_dict(tok_row.get("stages"))
        h_raw = as_dict(tst.get("history_build_raw"))
        h_alloc = as_dict(tst.get("history_build_allocated"))
        r_s = as_dict(tst.get("retrieval"))
        a_s = as_dict(tst.get("answer"))
        j_s = as_dict(tst.get("judge"))
        q_tot_tok = fmt_actual_logical(
            tok_actual_val(tok_row, "query_llm_total_tokens"),
            tok_logical_val(tok_row, "query_llm_logical_total_tokens", "query_llm_total_tokens"),
        )
        al_tot_tok = fmt_actual_logical(
            tok_actual_val(tok_row, "allocated_llm_total_tokens"),
            tok_logical_val(
                tok_row, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"
            ),
        )
        tok_items = [
            '<span class="q-perf-label">Token（实际 / 含缓存等效）</span>',
            f"<span>单题查询 <strong>{escape(q_tot_tok)}</strong>"
            f"（检索 {escape(fmt_actual_logical(tok_actual_val(r_s), tok_logical_val(r_s)))}"
            f" · 作答 {escape(fmt_actual_logical(tok_actual_val(a_s), tok_logical_val(a_s)))}"
            f" · 判分 {escape(fmt_actual_logical(tok_actual_val(j_s), tok_logical_val(j_s)))}"
            "）</span>",
            f"<span>记忆构建均摊 <strong>"
            f"{escape(fmt_actual_logical(tok_actual_val(h_alloc), tok_logical_val(h_alloc)))}"
            "</strong>"
            f"（原始 {escape(fmt_actual_logical(tok_actual_val(h_raw), tok_logical_val(h_raw)))}"
            "）</span>",
            f"<span>单题均摊总计 <strong>{escape(al_tot_tok)}</strong></span>",
            f"<span>均摊 Embedding <strong>"
            f"{fmt_num(tok_row.get('allocated_embedding_tokens'))}</strong></span>",
        ]
        perf_rows.append(f'<div class="q-perf-row">{"".join(tok_items)}</div>')
    return f'<div class="q-perf-strip">{"".join(perf_rows)}</div>' if perf_rows else ""


def _render_gold_table_html(gold_items: Sequence[Mapping[str, Any]]) -> str:
    if not gold_items:
        return ""
    rows: list[list[str]] = []
    for g in gold_items:
        persisted = g.get("persisted_in_store")
        store_cell = (
            '<span class="badge pass">已入库</span>'
            if persisted is True
            else ('<span class="badge fail">未落库</span>' if persisted is False else "—")
        )
        if g.get("retrieved_in_top_k"):
            rank_cell = f'<span class="badge pass">第 {escape(str(g["retrieved_rank"]))} 位</span>'
            if g.get("timestamp") and g.get("retrieved_content_has_date") is False:
                rank_cell += ' <span class="badge warn">文本缺日期</span>'
        else:
            rank_cell = '<span class="badge fail">未命中</span>'
        raw_gold = str(g.get("text") or "")
        text_html = escape(raw_gold or "—")
        for s in g.get("persisted_snippets") or ():
            sn_ts = escape(str(s.get("timestamp") or "无时间"))
            sn_content = str(s.get("content") or "")
            if texts_identical_ignoring_ws(raw_gold, sn_content):
                text_html += (
                    "<div class='snippet snippet-same'>"
                    f"落库记忆与原始对话一致（时间：<code>{sn_ts}</code>）</div>"
                )
            else:
                text_html += (
                    f"<div class='snippet'>落库记忆（<code>{sn_ts}</code>）："
                    f"{escape(sn_content)}</div>"
                )
        ev_id = escape(str(g.get("event_id") or g.get("session_id") or "—"))
        rows.append(
            [
                f"<code>{ev_id}</code>",
                escape(str(g.get("timestamp") or "—")),
                store_cell,
                rank_cell,
                text_html,
            ]
        )
    return "<h4>标准证据核查</h4>" + html_table_raw(
        ["证据标识", "原始时间", "入库状态", "Top K 命中", "原始对话 / 落库记忆"], rows
    )


def _render_contexts_html(q: Mapping[str, Any]) -> str:
    ctxs = q.get("retrieved_contexts") or []
    if not ctxs:
        return ""
    try:
        max_chars = int(os.getenv("MINI8_HTML_MAX_CONTEXT_CHARS", "4000") or "4000")
    except ValueError:
        max_chars = 4000
    trs: list[str] = []
    for c in ctxs:
        is_gold = bool(c.get("is_gold"))
        raw_content = str(c.get("content") or "—")
        if not is_gold and max_chars > 0 and len(raw_content) > max_chars:
            raw_content = (
                raw_content[:max_chars] + f" ... [已截断，原文共 {len(raw_content)} 字符，"
                "完整文本见 daily_eval_report.json]"
            )
        tr_cls = ' class="gold-hit"' if is_gold else ""
        gold_badge = '<span class="badge pass">★ 金标</span>' if is_gold else "—"
        trs.append(
            f"<tr{tr_cls}>"
            f'<td class="num">{escape(str(c.get("rank", "—")))}</td>'
            f'<td class="col-nowrap">{gold_badge}</td>'
            f'<td class="num">{escape(fmt_num(c.get("score"), digits=4))}</td>'
            f'<td class="col-nowrap"><code>{escape(str(c.get("timestamp") or "—"))}</code></td>'
            f"<td>{escape(raw_content)}</td></tr>"
        )
    actual_k = escape(fmt_num(q.get("actual_k")))
    return (
        "<details class='sub-details'>"
        f"<summary>展开查看实际召回片段（共保留 {len(ctxs)} 条 / 实际召回 {actual_k} 条，"
        "绿色高亮为金标命中）</summary>"
        "<div class='scroll'><table><thead><tr>"
        '<th class="num">排名</th><th class="col-nowrap">金标</th><th class="num">分数</th>'
        '<th class="col-nowrap">元数据时间</th><th>送入作答模型的实际文本</th>'
        f"</tr></thead><tbody>{''.join(trs)}</tbody></table></div></details>"
    )


def render_question_detail_body_html(
    q: Mapping[str, Any],
    *,
    tok_row: Mapping[str, Any] | None = None,
    dur_row: Mapping[str, Any] | None = None,
) -> str:
    """Render the inline expandable detail body for one question row."""
    diag = as_dict(q.get("diagnosis"))
    diag_code = str(diag.get("code") or "")
    is_failed = bool(diag_code and diag_code != "passed")
    q_time_lbl = question_time_label(str(q.get("source_id") or ""))
    q_time_tag = (
        f' <span class="muted">（{q_time_lbl}：'
        f"<code>{escape(str(q['question_time']))}</code>）</span>"
        if q.get("question_time")
        else ""
    )
    kv_rows = [
        "<div class='kv-row'><div class='kv-k'>题干</div>"
        f"<div class='kv-v'>{escape(str(q.get('question') or '') or '—')}{q_time_tag}</div></div>"
    ]
    if q.get("reference_answers"):
        ref_str = escape(" / ".join(q["reference_answers"]))
        kv_rows.append(
            "<div class='kv-row'><div class='kv-k'>标准答案</div>"
            f"<div class='kv-v'><strong>{ref_str}</strong></div></div>"
        )
    if q.get("rubric_items"):
        rubric_li = "".join(f"<li>{escape(str(r))}</li>" for r in q["rubric_items"])
        kv_rows.append(
            "<div class='kv-row'><div class='kv-k'>评分要点</div>"
            f"<div class='kv-v'><ul class='compact-list'>{rubric_li}</ul></div></div>"
        )
    raw_ans = str(q.get("model_answer") or "")
    final_ans, has_cot = extract_final_answer(raw_ans)
    if final_ans:
        kv_rows.append(
            "<div class='kv-row'><div class='kv-k'>模型最终答案</div>"
            f"<div class='kv-v'>{render_inline_bold_html(final_ans)}</div></div>"
        )
    if q.get("error"):
        kv_rows.append(
            "<div class='kv-row'><div class='kv-k'>运行报错</div>"
            f"<div class='kv-v'><code>{escape(str(q['error']))}</code></div></div>"
        )
    if q.get("judge_rationale"):
        kv_rows.append(
            "<div class='kv-row'><div class='kv-k'>判分理由</div>"
            f"<div class='kv-v'>{escape(str(q['judge_rationale']))}</div></div>"
        )
    if raw_ans and has_cot:
        kv_rows.append(
            "<div class='kv-row'><div class='kv-k'>推理过程</div><div class='kv-v'>"
            "<details class='sub-details' style='margin-top:0'>"
            f"<summary>展开查看完整作答推理（{len(raw_ans)} 字）</summary>"
            f"<pre class='ans' style='margin-top:6px'>{escape(raw_ans)}</pre>"
            "</details></div></div>"
        )
    reason_html = (
        f'<div class="diag-reason"><strong>根因判定：</strong>{diagnosis_badge_html(diag)} '
        f"{escape(str(diag.get('reason') or '—'))}</div>"
        if is_failed
        else ""
    )
    mem_slot = (
        f'<div class="q-mem-links" data-qid="{escape(str(q.get("query_id") or ""))}" '
        f'data-hid="{escape(str(q.get("history_id") or ""))}" hidden></div>'
        if q.get("history_id")
        else ""
    )
    gold_html = _render_gold_table_html(as_dict(q.get("evidence_check")).get("gold_items") or ())
    return (
        '<div class="diag-body">'
        f"{_render_perf_strip(tok_row, dur_row)}{mem_slot}{reason_html}"
        f'<div class="kv-grid">{"".join(kv_rows)}</div>'
        f"{gold_html}{_render_contexts_html(q)}</div>"
    )
