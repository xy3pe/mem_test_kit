"""Markdown renderer for the daily multi-subject comparison summary."""

from __future__ import annotations

import re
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
    md_code_fence,
    md_inline,
    md_table,
    question_time_label,
)
from mem_eval_workbench.reporting.migrations import normalize_daily_summary


def diff_category_label(category: str) -> str:
    """Translate summary diff category slug to Chinese label."""
    return {
        "baseline_loss": "基线落后（需关注）",
        "baseline_win": "基线领先",
        "other_diff": "其他差异",
    }.get(category, category)


def _cell_result_with_diag_md(cell: Mapping[str, Any]) -> str:
    res = str(cell.get("result_label") or "—")
    diag = as_dict(cell.get("diagnosis"))
    code, lbl = str(diag.get("code") or ""), str(diag.get("label") or "")
    return f"{res}（{lbl}）" if (code and code != "passed" and lbl) else res


def _md_links(row: Mapping[str, Any]) -> str:
    raw_parts = (
        f"[HTML]({row['report_html']})" if row.get("report_html") else "",
        f"[MD]({row['report_md']})" if row.get("report_md") else "",
        f"[JSON]({row['report_json']})" if row.get("report_json") else "",
    )
    parts = [part for part in raw_parts if part]
    return " · ".join(parts) or "—"


def _render_diff_details_md(
    questions: Sequence[Mapping[str, Any]],
    labels: Sequence[str],
    *,
    group_idx: int = 1,
    max_items: int = 50,
) -> tuple[list[str], set[int]]:
    if not questions:
        return [], set()
    out: list[str] = ["", "#### 差异题逐题根因对照", ""]
    anchored: set[int] = set()
    for q_idx, q in enumerate(questions[:max_items], start=1):
        anchored.add(q_idx)
        out.extend(_render_single_diff_md(q, labels, group_idx, q_idx))
    if len(questions) > max_items:
        out.append(f"> 其余 {len(questions) - max_items} 道差异题详见 `daily-summary.json`。")
    return out, anchored


def _render_single_diff_md(
    q: Mapping[str, Any], labels: Sequence[str], group_idx: int, q_idx: int
) -> list[str]:
    q_prev = re.sub(r"[\r\n]+", " ", str(q.get("question_preview") or "")).strip()
    out = [
        f'<a id="diff-g{group_idx}-{q_idx}"></a>',
        "<details>",
        (
            f"<summary><strong>{escape(diff_category_label(q['category']))}</strong>"
            f" · {escape(str(q['dataset_name']))}"
            f" · <code>{escape(str(q['query_id']))}</code>"
            f" · {escape(fmt_task_family(q['canonical_family']))}"
            f" — {escape(q_prev or '—')}</summary>"
        ),
        "",
    ]
    q_t_lbl = question_time_label(str(q.get("source_id") or ""))
    q_time = f"（{q_t_lbl}：`{md_inline(q['question_time'])}`）" if q.get("question_time") else ""
    out.append(
        f"- **题干**{q_time}：{md_inline(q.get('question') or q.get('question_preview')) or '—'}"
    )
    if q.get("reference_answers"):
        out.append(f"- **标准答案**：{' / '.join(md_inline(x) for x in q['reference_answers'])}")
    if q.get("rubric_items"):
        out.append(f"- **评分要点**：{'；'.join(md_inline(x) for x in q['rubric_items'])}")
    for g in q.get("gold_evidence") or ():
        gid = g.get("event_id") or g.get("session_id") or "—"
        gts = f" [{md_inline(g['timestamp'])}]" if g.get("timestamp") else ""
        out.append(f"- **标准证据** `{gid}`{gts}：{md_inline(g.get('text')) or '—'}")
    for lbl in labels:
        out.extend(_render_diff_subject_md(lbl, as_dict(q["per_subject"].get(lbl))))
    out.extend(["", f"[↑ 返回差异题聚焦](#g{group_idx}-s5)", "", "</details>", ""])
    return out


def _render_diff_subject_md(lbl: str, cell: Mapping[str, Any]) -> list[str]:
    diag = as_dict(cell.get("diagnosis"))
    ev_str = f" · 证据命中 {cell['evidence_hit']}" if cell.get("evidence_hit") else ""
    diag_str = (
        f" · **{md_inline(diag.get('label'))}**：{md_inline(diag.get('reason'))}"
        if diag.get("code") and diag.get("code") != "passed"
        else ""
    )
    out = ["", f"**{lbl}**：结果 `{cell.get('result_label', '—')}`{ev_str}{diag_str}"]
    raw_ans = str(cell.get("model_answer") or "")
    final_ans, has_cot = extract_final_answer(raw_ans)
    if final_ans:
        out.append(f"- 最终答案：{md_inline(final_ans)}")
    if cell.get("judge_rationale"):
        out.append(f"- 判分理由：{md_inline(cell['judge_rationale'])}")
    if cell.get("error"):
        out.append(f"- 报错：`{md_inline(cell['error'])}`")
    if raw_ans and has_cot:
        out.extend(md_code_fence(raw_ans[:600] + "…" if len(raw_ans) > 600 else raw_ans, "text"))
    for c in cell.get("top_contexts") or ():
        star = "★" if c.get("is_gold") else "•"
        c_ts, c_content = str(c.get("timestamp") or ""), str(c.get("content") or "")
        ts_s = (
            f"[{md_inline(c_ts)}] "
            if c_ts and not context_already_has_timestamp(c_ts, c_content)
            else ""
        )
        out.append(f"  - {star} #{c.get('rank')} {ts_s}{md_inline(c_content)}")
    return out


def _render_group_md(group: Mapping[str, Any], g_idx: int) -> list[str]:
    sel_key = group["selection_key"]
    labels = group["subject_labels"]
    base_label = group["baseline_label"]
    acc_m = group["2_accuracy_matrix"]
    diffs = group["5_question_diffs"]
    lines = [
        f"## 样本集：`{sel_key}`",
        "",
        f"> 参与对比对象数：{group['subject_count']} | 对比基线：**{base_label}**",
        "",
        "### 1. 当日总览对比",
        "",
        *md_table(
            [
                "测试对象（配置组）",
                "类型",
                "代码版本",
                "完成题数",
                "总正确率",
                "较基线",
                "较上次",
                "对错题正确率",
                "按点打分均分",
                "LLM Token",
                "Embedding Token",
                "总耗时（秒）",
                "LLM 缓存",
                "Embedding 缓存",
                "详细报告",
            ],
            [
                [
                    f"**{r['label']}**" if r["is_baseline"] else r["label"],
                    "自研" if r["subject_type"] == "agent_memory" else "竞品",
                    f"`{r['commit']}`" if r["commit"] else "—",
                    f"{r.get('succeeded_questions', 0)}/{r.get('planned_questions', 0)}",
                    fmt_pct(r.get("overall_mean_score_percent")),
                    "基线"
                    if r["is_baseline"]
                    else fmt_pct(r.get("delta_vs_baseline_percent"), signed=True),
                    fmt_pct(r.get("delta_vs_prev_percent"), signed=True),
                    f"{r['binary_correct']}/{r['binary_total']}（{fmt_pct(r.get('binary_accuracy_percent'))}）"
                    if r.get("binary_total")
                    else "—",
                    fmt_num(r.get("continuous_mean_score"), digits=4),
                    fmt_num(r.get("llm_total_tokens")),
                    fmt_num(r.get("embedding_total_tokens")),
                    fmt_num(r.get("total_wall_seconds"), digits=1),
                    fmt_pct(r.get("llm_cache_hit_rate_percent")),
                    fmt_pct(r.get("embedding_cache_hit_rate_percent")),
                    _md_links(r),
                ]
                for r in group["1_overview"]
            ],
        ),
        "",
        "### 2. 分数据集 & 分题型得分矩阵",
        "",
        "#### 按数据集对比",
        "",
        *md_table(
            ["数据集", "评分指标", *labels],
            [
                [
                    ds["dataset_name"],
                    fmt_metric_name(ds["metric_name"]),
                    *[
                        _ds_cell_md(ds["per_subject"][lbl], is_base=(lbl == base_label))
                        for lbl in labels
                    ],
                ]
                for ds in acc_m["by_dataset"]
            ],
        ),
        "",
        "#### 按题型对比",
        "",
        *md_table(
            ["题型", "题数", *labels],
            [
                [
                    fmt_task_family(fam["canonical_family"]),
                    fam["question_count"],
                    *[fmt_pct(fam["per_subject"][lbl].get("mean_score_percent")) for lbl in labels],
                ]
                for fam in acc_m["by_family"]
            ],
        ),
        "",
        "### 3. 分阶段 Token 消耗与耗时对比",
        "",
        *md_table(
            [
                "测试对象（配置组）",
                "记忆构建 Token",
                "记忆检索 Token",
                "答案生成 Token",
                "自动判分 Token",
                "LLM Token（实际 / 含缓存等效）",
                "Embedding Token",
                "整轮耗时（秒）",
                "写入 P50/P95（ms/turn）",
                "检索 P50/P95（ms，本地 P95）",
                "用户 E2E P50/P95（秒）",
                "记忆构建均值（秒）",
                "单题查询 P50/P95（秒）",
            ],
            [_stage_row_md(r) for r in group["3_stage_cost_and_duration"]],
        ),
        "",
        "### 4. LLM 缓存与 Embedding 缓存命中率对比",
        "",
        *md_table(
            [
                "测试对象（配置组）",
                "LLM 命中 / 查询",
                "LLM 命中率",
                "LLM 节省 Token",
                "Embedding 命中 / 查询（条）",
                "Embedding 按条命中率",
                "Embedding 整批命中率",
            ],
            [
                [
                    r["label"],
                    f"{fmt_num(r['llm_hits'])} / {fmt_num(r['llm_lookups'])}",
                    fmt_pct(r["llm_hit_rate_percent"]),
                    fmt_num(r["llm_saved_tokens"]),
                    f"{fmt_num(r['embed_item_hits'])} / {fmt_num(r['embed_item_lookups'])}",
                    fmt_pct(r["embed_item_hit_rate_percent"]),
                    fmt_pct(r["embed_batch_full_hit_rate_percent"]),
                ]
                for r in group["4_cache_comparison"]
            ],
        ),
        "",
        f'<a id="g{g_idx}-s5"></a>',
        "### 5. 差异题聚焦",
        "",
        (
            f"> 共 {diffs['total_questions']} 题：结果一致 {diffs['all_agree_count']} 题，"
            f"存在差异 **{diffs['diff_count']}** 题（**基线落后 {diffs['baseline_loss_count']} 题**"
            f" · 基线领先 {diffs['baseline_win_count']} 题 · "
            f"其他差异 {diffs['other_diff_count']} 题；基准：**{diffs['baseline_label']}**）"
        ),
        "",
    ]
    if diffs["questions"]:
        diff_detail_md, anchored = _render_diff_details_md(
            diffs["questions"], labels, group_idx=g_idx
        )
        lines.extend(
            md_table(
                ["类别", "数据集", "题目 ID", "题型", *labels, "题干预览"],
                [
                    [
                        f"[{diff_category_label(q['category'])}](#diff-g{g_idx}-{q_idx})"
                        if q_idx in anchored
                        else diff_category_label(q["category"]),
                        q["dataset_name"],
                        f"`{q['query_id']}`",
                        fmt_task_family(q["canonical_family"]),
                        *[_cell_result_with_diag_md(q["per_subject"][lbl]) for lbl in labels],
                        q["question_preview"] or "—",
                    ]
                    for q_idx, q in enumerate(diffs["questions"], start=1)
                ],
            )
        )
        lines.extend(diff_detail_md)
    else:
        lines.append("当前分组内各测试对象在全部题目上的结果完全一致（或仅含 1 个测试对象）。")

    hist_runs = group.get("historical_runs") or []
    if hist_runs:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>当日历史 / 未完成运行记录（共 {len(hist_runs)} 次，点击展开）</summary>",
                "",
                *md_table(
                    [
                        "运行目录",
                        "测试对象（配置组）",
                        "代码版本",
                        "开始时间",
                        "完成题数",
                        "总正确率",
                        "LLM Token",
                        "总耗时（秒）",
                        "归档原因",
                        "详细报告",
                    ],
                    [
                        [
                            f"`{h['run_dir']}`",
                            (
                                f"{h.get('subject_name') or h.get('subject_id')} "
                                f"({h.get('config_group')})"
                            )
                            if h.get("config_group")
                            else str(h.get("subject_name") or h["label"]),
                            f"`{h['commit']}`" if h.get("commit") else "—",
                            f"`{h['started_at']}`" if h.get("started_at") else "—",
                            f"{h.get('succeeded_questions', 0)}/{h.get('planned_questions', 0)}",
                            fmt_pct(h.get("overall_mean_score_percent")),
                            fmt_num(h.get("llm_total_tokens")),
                            fmt_num(h.get("total_wall_seconds"), digits=1),
                            h.get("archive_reason") or "—",
                            _md_links(h),
                        ]
                        for h in hist_runs
                    ],
                ),
                "",
                "</details>",
            ]
        )
    return lines


def _ds_cell_md(cell: Mapping[str, Any], *, is_base: bool) -> str:
    base_s = fmt_pct(cell.get("mean_score_percent"))
    delta = cell.get("delta_vs_baseline_percent")
    if is_base or delta is None:
        return base_s
    return f"{base_s}（{fmt_pct(delta, signed=True)}）"


def _stage_row_md(row: Mapping[str, Any]) -> list[Any]:
    ls = as_dict(row.get("latency_summary"))
    qt = row["duration_by_stage_seconds"]["query_total"]
    qt_tail = qt["p95"] if qt.get("p95") is not None else qt["p90"]
    w50, w95 = (
        fmt_num(ls.get("add_turn_p50_ms"), digits=1),
        fmt_num(ls.get("add_turn_p95_ms"), digits=1),
    )
    write_str = f"{w50} / {w95}"
    if ls.get("write_mode") == "async":
        write_str += f" (异步均摊 {fmt_num(ls.get('add_effective_turn_ms'), digits=1)})"
    r50 = fmt_num(ls.get("retrieval_p50_ms"), digits=1)
    r95 = fmt_num(ls.get("retrieval_p95_ms"), digits=1)
    rl95 = fmt_num(ls.get("retrieval_local_p95_ms"), digits=1)
    e50 = fmt_num(ls.get("user_e2e_p50_s"), digits=2)
    e95 = fmt_num(ls.get("user_e2e_p95_s"), digits=2)
    return [
        row["label"],
        fmt_num(row["tokens_by_stage"]["history_build"]["total_tokens"]),
        fmt_num(row["tokens_by_stage"]["retrieval"]["total_tokens"]),
        fmt_num(row["tokens_by_stage"]["answer"]["total_tokens"]),
        fmt_num(row["tokens_by_stage"]["judge"]["total_tokens"]),
        f"{fmt_num(row['all_llm_total_tokens'])} / {fmt_num(row['all_llm_logical_tokens'])}",
        fmt_num(row["all_embedding_tokens"]),
        fmt_num(row["run_wall_seconds"], digits=1),
        write_str,
        f"{r50} / {r95} (本地 {rl95})",
        f"{e50} / {e95}",
        fmt_num(row["duration_by_stage_seconds"]["history_build"]["mean"], digits=2),
        f"{fmt_num(qt['p50'], digits=2)} / {fmt_num(qt_tail, digits=2)}",
    ]


def render_daily_summary_markdown(summary: Mapping[str, Any]) -> str:
    """Render the multi-subject daily summary report as Markdown."""
    doc = normalize_daily_summary(summary)
    active_cnt = doc["active_subject_runs"]
    archived_cnt = doc["archived_subject_runs"]
    runs_desc = (
        f"主对比 {active_cnt} 份最新有效报告"
        f"（另归档同日历史/未完成 {archived_cnt} 份，共 {doc['total_subject_runs']} 份）"
        if archived_cnt
        else f"共 {doc['total_subject_runs']} 份评测报告"
    )
    sha_short = str(doc.get("summary_content_sha256", ""))[:12]
    lines = [
        f"# 每日评测汇总报告 — {doc['run_date']}",
        "",
        (
            f"> 评测日期：{doc['run_date']} | 生成时间：{doc['generated_at']} | "
            f"{runs_desc} / {doc['selection_group_count']} 个样本集分组 | "
            f"校验摘要：`{sha_short}`"
        ),
        "",
    ]
    if doc.get("skipped_runs"):
        lines.extend(
            [
                "> [!WARNING]",
                f"> 跳过 {len(doc['skipped_runs'])} 份损坏或不可读的报告："
                + ", ".join(f"`{it['run_dir']}`（{it['reason']}）" for it in doc["skipped_runs"]),
                "",
            ]
        )
    groups = doc.get("selection_groups") or []
    if not groups:
        lines.extend(["当日尚无可用的评测报告。", ""])
        return "\n".join(lines)
    for g_idx, group in enumerate(groups, start=1):
        lines.extend(_render_group_md(group, g_idx))
        lines.extend(["", "---", ""] if g_idx < len(groups) else [""])
    return "\n".join(lines)


__all__ = ["diff_category_label", "render_daily_summary_markdown"]
