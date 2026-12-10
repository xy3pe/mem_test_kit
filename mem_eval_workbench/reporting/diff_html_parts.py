"""Latency, question-row, config-diff, and unpaired HTML fragments for diff reports."""

from __future__ import annotations

import json
from collections.abc import Mapping
from html import escape
from typing import Any
from urllib.parse import quote

from mem_eval.metrics.failure_diagnosis import failure_tone
from mem_eval_workbench.reporting.diff_md import fmt_latency_gate_basis_note
from mem_eval_workbench.reporting.formatters import fmt_num, is_finite_number
from mem_eval_workbench.reporting.theme import render_delta_bar_html


def score_badge_html(side: Mapping[str, Any]) -> str:
    """Render a semantic score badge for one side of a paired question."""
    label = str(side.get("result_label") or "—")
    score = side.get("score")
    if label == "对":
        return '<span class="badge pass">对</span>'
    if label == "错":
        return '<span class="badge fail">错</span>'
    if is_finite_number(score):
        val = float(score)
        if val >= 1.0 - 1e-6:
            return f'<span class="badge pass">满分 {val:.3f}</span>'
        if val > 1e-6:
            return f'<span class="badge warn">部分 {val:.3f}</span>'
        if val < -1e-6:
            return f'<span class="badge fail">负分 {val:.3f}</span>'
        return f'<span class="badge fail">零分 {val:.3f}</span>'
    return f'<span class="badge neutral">{escape(label)}</span>'


def render_html_latency_section(lat_cmp: Mapping[str, Any]) -> str:
    """Render the paired latency comparison table and cache comparability banner."""
    if not lat_cmp:
        return ""
    lw = lat_cmp.get("write") or {}
    lr = lat_cmp.get("retrieval_paired_net_ms") or {}
    lr_cold = lat_cmp.get("retrieval_paired_both_cold_ms") or {}
    lr_warm = lat_cmp.get("retrieval_paired_both_warm_ms") or {}
    ll = lat_cmp.get("retrieval_paired_local_ms") or {}
    le = lat_cmp.get("user_e2e_paired_seconds") or {}
    le_cold = lat_cmp.get("user_e2e_paired_both_cold_seconds") or {}
    cache_cmp = lat_cmp.get("cache_comparability") or {}

    def _p(dist: Mapping[str, Any], side: str, digits: int) -> str:
        node = dist.get(side) or {}
        return (
            f"{fmt_num(node.get('p50'), digits=digits)} / {fmt_num(node.get('p95'), digits=digits)}"
        )

    rows: list[tuple[str, str, str, str, Any]] = [
        (
            "写入单轮接口返回（ms/turn）",
            "—",
            f"{fmt_num(lw.get('base_ack_p50_ms'), digits=1)} / "
            f"{fmt_num(lw.get('base_ack_p95_ms'), digits=1)}",
            f"{fmt_num(lw.get('head_ack_p50_ms'), digits=1)} / "
            f"{fmt_num(lw.get('head_ack_p95_ms'), digits=1)}",
            lw.get("delta_ack_p95_pct"),
        ),
        (
            "写入端到端均摊（含异步排空，ms/turn）",
            "—",
            fmt_num(lw.get("base_effective_mean_ms"), digits=1),
            fmt_num(lw.get("head_effective_mean_ms"), digits=1),
            lw.get("delta_effective_mean_pct"),
        ),
        (
            "配对检索净耗时 P50 / P95（ms，混合）",
            str(lr.get("paired_count", 0)),
            _p(lr, "base", 1),
            _p(lr, "head", 1),
            lr.get("delta_p95_pct"),
        ),
    ]
    if (lr_cold.get("paired_count") or 0) > 0:
        rows.append(
            (
                "配对检索净耗时 P50 / P95（ms，双冷）",
                str(lr_cold.get("paired_count", 0)),
                _p(lr_cold, "base", 1),
                _p(lr_cold, "head", 1),
                lr_cold.get("delta_p95_pct"),
            )
        )
    if (lr_warm.get("paired_count") or 0) > 0:
        rows.append(
            (
                "配对检索净耗时 P50 / P95（ms，双暖）",
                str(lr_warm.get("paired_count", 0)),
                _p(lr_warm, "base", 1),
                _p(lr_warm, "head", 1),
                lr_warm.get("delta_p95_pct"),
            )
        )
    rows.extend(
        [
            (
                "配对检索本地引擎 P50 / P95（ms）",
                str(ll.get("paired_count", 0)),
                _p(ll, "base", 1),
                _p(ll, "head", 1),
                ll.get("delta_p95_pct"),
            ),
            (
                "配对用户侧 E2E P50 / P95（s，不含判分）",
                str(le.get("paired_count", 0)),
                _p(le, "base", 2),
                _p(le, "head", 2),
                le.get("delta_p95_pct"),
            ),
        ]
    )
    if (le_cold.get("paired_count") or 0) > 0:
        rows.append(
            (
                "配对用户侧 E2E P50 / P95（s，双冷无缓存）",
                str(le_cold.get("paired_count", 0)),
                _p(le_cold, "base", 2),
                _p(le_cold, "head", 2),
                le_cold.get("delta_p95_pct"),
            )
        )
    trs = "".join(
        f'<tr><td class="col-nowrap"><strong>{escape(lbl)}</strong></td>'
        f'<td class="num">{escape(cnt)}</td><td class="num">{escape(b_txt)}</td>'
        f'<td class="num">{escape(h_txt)}</td><td class="num">'
        f"{render_delta_bar_html(pct, max_abs=50.0, lower_is_better=True, unit='%', digits=1)}"
        "</td></tr>"
        for lbl, cnt, b_txt, h_txt, pct in rows
    )
    basis_note = fmt_latency_gate_basis_note(lat_cmp)
    basis_html = f'<p class="note">{escape(basis_note)}</p>' if basis_note else ""
    status_str = escape(str(cache_cmp.get("status") or "not_comparable_due_to_cache"))
    cache_warn = (
        '<div class="warn-banner" style="margin:8px 0">'
        f"<strong>时延不可直接对比（<code>{status_str}</code>）</strong>"
        f"<div>{escape(str(cache_cmp.get('message') or ''))}</div></div>"
        if isinstance(cache_cmp, Mapping) and not cache_cmp.get("comparable", True)
        else ""
    )
    return (
        "<h2>配对时延对比（下降为绿 / 上升为红）</h2>"
        f"{cache_warn}{basis_html}"
        '<div class="scroll"><table><thead><tr>'
        '<th class="col-nowrap">时延指标</th><th class="num">配对样本</th>'
        '<th class="num">Base (P50 / P95)</th><th class="num">Head (P50 / P95)</th>'
        f'<th class="num">P95 变化</th></tr></thead><tbody>{trs}</tbody></table></div>'
    )


def _side_detail_parts(
    side: Mapping[str, Any], task_id: str, hid_val: str, qid_enc: str
) -> tuple[str, str, str]:
    lat: list[str] = []
    if is_finite_number(side.get("retrieval_ms")):
        lat.append(f"检索 {side['retrieval_ms']:.1f}ms")
    if is_finite_number(side.get("user_e2e_seconds")):
        lat.append(f"E2E {side['user_e2e_seconds']:.2f}s")
    lat_txt = (" · " + " / ".join(lat)) if lat else ""
    preview = side.get("retrieved_preview") or ()
    sep = escape("\n---\n")
    ret = (
        '<div class="sub-meta" style="margin-top:8px"><strong>召回片段预览（Top 3）</strong></div>'
        f"<pre>{sep.join(escape(x) for x in preview)}</pre>"
        if preview
        else ""
    )
    hid_enc = escape(quote(hid_val, safe=""))
    link = (
        ' <a class="chip" style="float:right;font-size:.74rem;padding:2px 8px;text-decoration:none"'
        f' href="/#/storage?task={escape(quote(task_id, safe=""))}'
        f'&amp;history={hid_enc}&amp;query={qid_enc}"'
        ' target="_blank" rel="noopener noreferrer">查看样本记忆 ↗</a>'
        if (task_id and hid_val)
        else ""
    )
    return lat_txt, ret, link


def render_html_question_row(
    idx: int,
    q: Mapping[str, Any],
    labels: tuple[str, str],
    mem_ids: tuple[str, str],
) -> str:
    """Render one paired question summary row plus its hidden side-by-side detail row."""
    change = q["change"]
    row_id = f"diff-detail-{idx}"
    badges = {
        "regressed": '<span class="badge fail">退化</span>',
        "improved": '<span class="badge pass">修复</span>',
    }
    change_badge = badges.get(change, '<span class="badge neutral">持平</span>')
    head_cls = (
        "side-improved"
        if change == "improved"
        else ("side-regressed" if change == "regressed" else "side-base")
    )
    search_blob = f"{q['query_id']} {q['dataset_name']} {q['family_label']} {q['question']}".lower()
    hid_val = str(q.get("history_id") or "")
    qid_enc = escape(quote(str(q["query_id"]), safe=""))
    b_lat, b_ret, b_link = _side_detail_parts(q["base"], mem_ids[0], hid_val, qid_enc)
    h_lat, h_ret, h_link = _side_detail_parts(q["head"], mem_ids[1], hid_val, qid_enc)
    refs_txt = " / ".join(str(x) for x in q["reference_answers"]) or "—"
    b_tone, h_tone = failure_tone(q["base"]["diag_code"]), failure_tone(q["head"]["diag_code"])
    b_reason = q["base"]["diag_reason"] or q["base"]["diag_label"]
    h_reason = q["head"]["diag_reason"] or q["head"]["diag_label"]
    return (
        f'<tr class="q-row" data-qid="{escape(q["query_id"])}" data-change="{escape(change)}" '
        f'data-ds="{escape(q["source_id"])}" data-search="{escape(search_blob)}" '
        f'data-target="{row_id}">'
        f'<td class="col-nowrap">{change_badge}</td>'
        f'<td class="col-nowrap"><code>{escape(q["query_id"])}</code></td>'
        f'<td class="col-nowrap">{escape(q["dataset_name"])}</td>'
        f'<td class="col-nowrap">{escape(q["family_label"])}</td>'
        f'<td class="col-nowrap">{score_badge_html(q["base"])} '
        f'<span class="badge {b_tone}">{escape(q["base"]["diag_label"])}</span></td>'
        f'<td class="col-nowrap">{score_badge_html(q["head"])} '
        f'<span class="badge {h_tone}">{escape(q["head"]["diag_label"])}</span></td>'
        f'<td class="num"><strong>{q["delta_score"]:+.3f}</strong></td></tr>'
        f'<tr id="{row_id}" class="detail-row" hidden><td colspan="7"><div class="detail-box">'
        f'<div class="kv-grid"><div class="kv-row"><div class="kv-k">题干</div>'
        f'<div class="kv-v">{escape(q["question"] or "—")}</div></div>'
        f'<div class="kv-row"><div class="kv-k">标准答案</div>'
        f'<div class="kv-v"><strong>{escape(refs_txt)}</strong></div></div></div>'
        f'<div class="cmp-cols"><div class="cmp-card side-base">'
        f"<h4>Base · {escape(labels[0])}{b_link}</h4>"
        f'<div class="sub-meta">证据命中：{escape(q["base"]["evidence_hit"])} · '
        f"根因：{escape(b_reason)}{escape(b_lat)}</div>"
        f"<pre>{escape(q['base']['model_answer'] or '（无作答文本）')}</pre>{b_ret}</div>"
        f'<div class="cmp-card {head_cls}"><h4>Head · {escape(labels[1])}{h_link}</h4>'
        f'<div class="sub-meta">证据命中：{escape(q["head"]["evidence_hit"])} · '
        f"根因：{escape(h_reason)}{escape(h_lat)}</div>"
        f"<pre>{escape(q['head']['model_answer'] or '（无作答文本）')}</pre>{h_ret}</div>"
        f"</div></div></td></tr>"
    )


def render_html_cfg_diff(cfg_diff: Mapping[str, Any]) -> str:
    """Render the collapsible Config Diff details table."""
    changes = cfg_diff.get("changes") or []
    if not changes and not cfg_diff.get("judge_changed"):
        return ""
    b_m = escape(str(cfg_diff.get("base_judge_model") or ""))
    h_m = escape(str(cfg_diff.get("head_judge_model") or ""))
    judge_warn = (
        '<p style="margin:0 0 8px;color:var(--warn-ink,#b45309);font-weight:600">'
        f"注意：Judge 判分模型发生变化（<code>{b_m}</code> → <code>{h_m}</code>），"
        "请谨慎区分系统改动与判分口径差异。</p>"
        if cfg_diff.get("judge_changed")
        else ""
    )
    rows_html = "".join(
        f"<tr><td><code>{escape(str(c['path']))}</code></td><td>{escape(str(c['kind']))}</td>"
        f"<td><code>{escape(json.dumps(c.get('base'), ensure_ascii=False))}</code></td>"
        f"<td><code>{escape(json.dumps(c.get('head'), ensure_ascii=False))}</code></td></tr>"
        for c in changes[:40]
    )
    trunc = (
        f'<p class="note">仅展示前 40 项，共 {len(changes)} 项变更'
        "（完整差异见 daily_diff.json）。</p>"
        if len(changes) > 40
        else ""
    )
    open_attr = "open" if len(changes) <= 8 else ""
    return (
        f'<details id="sec-cfg-diff" style="margin:12px 0" {open_attr}>'
        f"<summary><strong>配置与模型差异（Config Diff · 共 {len(changes)} 项变更）"
        "</strong></summary>"
        f'<div style="margin-top:8px">{judge_warn}{trunc}'
        '<div class="scroll"><table><thead><tr>'
        "<th>配置路径</th><th>变更</th><th>Base</th><th>Head</th></tr></thead>"
        f"<tbody>{rows_html}</tbody></table></div></div></details>"
    )


def render_html_unpaired(unpaired: Mapping[str, Any]) -> str:
    """Render the collapsible isolated unpaired/incomplete question table."""
    rows: list[str] = []
    buckets = (
        ("仅 Base 完成", "base_only"),
        ("仅 Head 完成", "head_only"),
        ("双边均未完成", "both_incomplete"),
    )
    for label, key in buckets:
        for item in unpaired.get(key) or ():
            if not isinstance(item, Mapping):
                continue
            b_st = item.get("base_status") or (item.get("base") or {}).get("status") or "—"
            h_st = item.get("head_status") or (item.get("head") or {}).get("status") or "—"
            ds_txt = str(item.get("dataset_name") or item.get("source_id") or "")
            qid = escape(str(item.get("query_id") or ""))
            rows.append(
                f'<tr><td class="col-nowrap"><span class="badge neutral">{escape(label)}'
                f'</span></td><td class="col-nowrap"><code>{qid}</code></td>'
                f'<td class="col-nowrap">{escape(ds_txt)}</td>'
                f'<td class="col-nowrap">{escape(str(b_st))}</td>'
                f'<td class="col-nowrap">{escape(str(h_st))}</td></tr>'
            )
    if not rows:
        return ""
    return (
        f"<details><summary>未进入配对交集的单边/未完成题目隔离清单（共 {len(rows)} 题，点击展开）"
        '</summary><div class="scroll" style="margin-top:10px"><table><thead><tr>'
        '<th class="col-nowrap">隔离分组</th><th class="col-nowrap">题目 ID</th>'
        '<th class="col-nowrap">数据集</th><th class="col-nowrap">Base 状态</th>'
        f'<th class="col-nowrap">Head 状态</th></tr></thead><tbody>{"".join(rows)}'
        "</tbody></table></div></details>"
    )
