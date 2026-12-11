"""Markdown renderer for the 6-section single-subject daily evaluation report."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from mem_eval.metrics.latency_stats import is_finite_number
from mem_eval_workbench.reporting.formatters import (
    as_dict,
    extract_final_answer,
    fmt_actual_logical,
    fmt_cache_mode,
    fmt_embed_digest,
    fmt_evidence_hit,
    fmt_metric_name,
    fmt_num,
    fmt_pct,
    fmt_question_status,
    fmt_ret_cache_tag,
    fmt_system_params,
    fmt_task_family,
    fmt_toggle,
    md_code_fence,
    md_inline,
    md_table,
    question_time_label,
    row_ret_ms,
    row_user_e2e_s,
    texts_identical_ignoring_ws,
    tok_actual_val,
    tok_logical_val,
)
from mem_eval_workbench.reporting.markdown_sections import render_s4_s5_s6_md
from mem_eval_workbench.reporting.migrations import normalize_daily_report
from mem_eval_workbench.reporting.report_collectors import mcp_report_rows


def _select_md_contexts(
    ctxs: Sequence[Mapping[str, Any]], *, top_limit: int = 12
) -> list[Mapping[str, Any]]:
    return [ctx for idx, ctx in enumerate(ctxs) if idx < top_limit or ctx.get("is_gold")]


def _is_failed_question(q: Mapping[str, Any]) -> bool:
    diag = q.get("diagnosis")
    return isinstance(diag, Mapping) and diag.get("code") not in {"", "passed"}


def _failed_questions_ordered(questions: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    failed = [q for q in questions if _is_failed_question(q)]
    failed.sort(
        key=lambda q: (0 if q.get("is_primary_cutoff", True) else 1, int(q.get("index") or 0))
    )
    return failed


def _render_gold_evidence_md(gold_items: Sequence[Mapping[str, Any]]) -> list[str]:
    rows: list[list[Any]] = []
    for g in gold_items:
        persisted = g.get("persisted_in_store")
        store_txt = "已入库" if persisted is True else ("未落库" if persisted is False else "—")
        if g.get("retrieved_in_top_k"):
            missing_date = g.get("timestamp") and g.get("retrieved_content_has_date") is False
            hit_txt = f"第 {g['retrieved_rank']} 位" + ("（文本缺日期）" if missing_date else "")
        else:
            hit_txt = "未命中"
        snippets = [s for s in (g.get("persisted_snippets") or ()) if s.get("content")]
        snip_suffix = ""
        if snippets:
            snip_parts = [
                "与原始对话一致"
                if texts_identical_ignoring_ws(
                    str(g.get("text") or ""), str(s.get("content") or "")
                )
                else str(s.get("content") or "")
                for s in snippets
            ]
            snip_suffix = " ｜ 落库记忆：" + "；".join(snip_parts)
        rows.append(
            [
                g.get("event_id") or g.get("session_id") or "—",
                g.get("timestamp") or "—",
                store_txt,
                hit_txt,
                (g.get("text") or "—") + snip_suffix,
            ]
        )
    return [
        "",
        "**标准证据核查**：",
        "",
        *md_table(["证据标识", "原始时间", "入库状态", "Top K 命中", "原文 / 抽取片段"], rows),
    ]


def _render_failed_question_details_md(
    questions: Sequence[Mapping[str, Any]], *, max_items: int = 80
) -> tuple[list[str], set[int]]:
    failed = _failed_questions_ordered(questions)
    if not failed:
        return [], set()
    cutoffs_present = sorted({int(q["top_k"]) for q in failed if q.get("top_k") is not None})
    cutoff_note = (
        f"，含多档位 Top {'/'.join(str(k) for k in cutoffs_present)}，主评档位优先"
        if len(cutoffs_present) > 1
        else ""
    )
    out: list[str] = ["", f"### 错题根因详情（共 {len(failed)} 题{cutoff_note}）", ""]
    anchored: set[int] = set()
    for q in failed[:max_items]:
        q_idx = int(q["index"])
        anchored.add(q_idx)
        out.extend(_render_single_failed_md(q, q_idx))
    if len(failed) > max_items:
        out.append(f"> 其余 {len(failed) - max_items} 道错题详见 `daily_eval_report.json`。")
    return out, anchored


def _render_single_failed_md(q: Mapping[str, Any], q_idx: int) -> list[str]:
    diag = as_dict(q.get("diagnosis"))
    ev = as_dict(q.get("evidence_check"))
    preview = re.sub(r"[\r\n]+", " ", str(q.get("question") or "")).strip()
    if len(preview) > 72:
        preview = preview[:71] + "…"
    out = [
        f'<a id="q-{q_idx}"></a>',
        "<details>",
        (
            f"<summary><strong>#{q_idx} · {escape(str(q['dataset_name']))}"
            f" · <code>{escape(str(q['query_id']))}</code></strong>"
            f" · {escape(fmt_task_family(q.get('canonical_family') or q.get('raw_family')))}"
            f" · Top {escape(str(q['top_k']))}"
            f" · 得分 {escape(fmt_num(q.get('score'), digits=4))}"
            f" · <strong>{escape(str(diag.get('label', '—')))}</strong>"
            f" — {escape(preview or '—')}</summary>"
        ),
        "",
        (
            f"- **诊断结论**：**{md_inline(diag.get('label', '—'))}** — "
            f"{md_inline(diag.get('reason', '—'))}"
        ),
    ]
    q_t_lbl = question_time_label(str(q.get("source_id") or ""))
    q_time = f"（{q_t_lbl}：`{md_inline(q['question_time'])}`）" if q.get("question_time") else ""
    out.append(f"- **题干**{q_time}：{md_inline(q.get('question')) or '—'}")
    if q.get("reference_answers"):
        out.append(f"- **标准答案**：{' / '.join(md_inline(r) for r in q['reference_answers'])}")
    if q.get("rubric_items"):
        out.append("- **评分要点**：" + "；".join(md_inline(r) for r in q["rubric_items"]))
    final_ans, has_cot = extract_final_answer(str(q.get("model_answer") or ""))
    if final_ans:
        out.append(f"- **模型最终答案**：{md_inline(final_ans)}")
    if q.get("error"):
        out.append(f"- **运行报错**：`{md_inline(q['error'])}`")
    if q.get("judge_rationale"):
        out.append(f"- **判分理由**：{md_inline(q['judge_rationale'])}")
    if q.get("model_answer") and has_cot:
        out.extend(["", "**完整作答过程**：", "", *md_code_fence(str(q["model_answer"]), "text")])
    if ev.get("gold_items"):
        out.extend(_render_gold_evidence_md(ev["gold_items"]))
    ctxs = q.get("retrieved_contexts") or []
    if ctxs:
        shown = _select_md_contexts(ctxs, top_limit=12)
        out.extend(
            [
                "",
                (
                    f"**实际召回片段（展示 {len(shown)} 条 / 共保留 {len(ctxs)} 条，"
                    "含全部金标命中）**："
                ),
                "",
                *md_table(
                    ["排名", "金标", "分数", "元数据时间", "送入作答模型的文本"],
                    [
                        [
                            c.get("rank", "—"),
                            "★ 命中" if c.get("is_gold") else "—",
                            fmt_num(c.get("score"), digits=4),
                            c.get("timestamp") or "—",
                            c.get("content") or "—",
                        ]
                        for c in shown
                    ],
                ),
            ]
        )
    out.extend(["", "[↑ 返回明细表](#每道题结果明细)", "", "</details>", ""])
    return out


def _fmt_md_ret_cell(drow: Mapping[str, Any]) -> str:
    rm = row_ret_ms(drow)
    if rm is None:
        return "—"
    parts: list[str] = []
    ctag = fmt_ret_cache_tag(drow.get("retrieval_cache_state"))
    if ctag:
        parts.append(ctag)
    if is_finite_number(drow.get("retrieval_local_ms")):
        parts.append(f"本地 {fmt_num(drow.get('retrieval_local_ms'), digits=1)}ms")
    extra = f"（{' · '.join(parts)}）" if parts else ""
    return f"{fmt_num(rm, digits=1)}{extra}"


def _render_s1_s2_md(report: Mapping[str, Any]) -> list[str]:
    s1, s2 = report["1_test_subject"], report["2_config_group"]
    sel = as_dict(s1.get("selection"))
    llm_cfg, emb_cfg = as_dict(s2.get("llm")), as_dict(s2.get("embedding"))
    cache_cfg = as_dict(s2.get("cache_policy"))
    status_rows: list[list[Any]] = []
    if s1.get("completion_reason"):
        reason = s1["completion_reason"]
        if reason == "time_boxed" and s1.get("time_limit_seconds"):
            hours = float(s1["time_limit_seconds"]) / 3600.0
            st_txt = f"达到时限提前优雅收尾（`time_boxed`，上限 {hours:.2f}h）"
        elif reason == "time_boxed":
            st_txt = "达到时限提前优雅收尾（`time_boxed`）"
        else:
            st_txt = f"`{reason}`"
        status_rows.append(["运行状态", st_txt])
    lines = [
        f"# 每日评测报告 — {s1['subject_name']}（{s2['config_group']}）",
        "",
        (
            f"> 评测日期：{s1['run_date']} | 生成时间：{report['generated_at']} | "
            f"任务编号：`{s1['run_id']}` | "
            f"校验摘要：`{str(report.get('report_content_sha256', ''))[:12]}`"
        ),
        "",
        "## 1. 测试对象",
        "",
        *md_table(
            ["字段", "内容"],
            [
                ["测试对象名称", s1["subject_name"]],
                ["对象标识", f"`{s1['subject_id']}`"],
                [
                    "对象类型",
                    "Agent Memory（自研）" if s1["subject_type"] == "agent_memory" else "竞品",
                ],
                *mcp_report_rows(s1),
                ["代码仓库", s1.get("repository") or "—"],
                *([] if not s1.get("ref") else [["代码分支 / 引用", f"`{s1['ref']}`"]]),
                ["被测代码版本", f"`{s1['commit']}`" if s1.get("commit") else "—"],
                ["评测工具版本", f"`{s1['kit_commit']}`" if s1.get("kit_commit") else "—"],
                ["任务编号", f"`{s1['run_id']}`"],
                ["评测日期", s1["run_date"]],
                [
                    "开始 / 结束时间",
                    f"{s1.get('started_at') or '—'} / {s1.get('finished_at') or '—'}",
                ],
                ["整轮总耗时（秒）", fmt_num(s1.get("total_wall_seconds"), digits=2)],
                *status_rows,
                [
                    "评测样本集",
                    f"样本集 `{sel.get('selection_key') or '—'}`，"
                    f"共 {sel.get('dataset_count', 0)} 个数据集"
                    f"（{', '.join(sel.get('datasets') or ())}），"
                    f"{sel.get('history_count', 0)} 份历史"
                    f"（{fmt_num(sel.get('event_count'))} 条事件），"
                    f"{sel.get('question_count', 0)} 道题",
                ],
            ],
        ),
        "",
        "## 2. 配置组",
        "",
        *md_table(
            ["配置项", "配置值"],
            [
                ["配置组名称", f"`{s2['config_group']}`"],
                ["配置说明", s2.get("description") or "—"],
                [
                    "检索深度档位",
                    ", ".join(f"Top {k}" for k in s2["cutoffs"])
                    + f"（主评 Top {s2['primary_cutoff']}）",
                ],
                ["并发数", fmt_num(s2.get("workers"))],
                [
                    "LLM 模型 / 服务地址",
                    f"`{llm_cfg.get('model', '—')}` @ `{llm_cfg.get('endpoint', '—')}`",
                ],
                [
                    "LLM 推理参数",
                    f"最大输出 Token：{fmt_num(llm_cfg.get('max_tokens'))} · "
                    f"深度思考：{fmt_toggle(llm_cfg.get('thinking_enabled'))} · "
                    f"温度：{fmt_num(llm_cfg.get('temperature'))}",
                ],
                [
                    "Embedding 模型 / 维度",
                    f"`{emb_cfg.get('model', '—')}`（{fmt_num(emb_cfg.get('dimensions'))} 维，"
                    f"模型版本：`{fmt_embed_digest(emb_cfg.get('digest'))}`）",
                ],
                ["系统参数", fmt_system_params(s2.get("system_params"))],
                [
                    "缓存策略",
                    f"LLM：{fmt_cache_mode(cache_cfg.get('llm_cache_mode'))} · "
                    f"Embedding：{fmt_cache_mode(cache_cfg.get('embedding_cache_mode'))}",
                ],
                ["方法指纹", f"`{s2.get('method_fingerprint') or '—'}`"],
            ],
        ),
    ]
    return lines


def _render_s3_md(s3: Mapping[str, Any], s4: Mapping[str, Any], s5: Mapping[str, Any]) -> list[str]:
    acc = s3["overall_accuracy"]
    lines = [
        "",
        f"## 3. 每道题的结果与总正确率（主评 Top {s3['primary_cutoff']}）",
        "",
        *md_table(
            ["总览指标", "数值"],
            [
                [
                    "计划题数 / 成功题数 / 失败 / 阻塞",
                    f"{acc['planned_questions']} / {acc['succeeded_questions']} / "
                    f"{acc['failed_questions']} / {acc['blocked_questions']}",
                ],
                [
                    "总正确率（综合均分 / 已评题）",
                    f"{fmt_pct(acc['overall_mean_score_percent'])} "
                    f"({fmt_num(acc['overall_mean_score'], digits=4)})",
                ],
                [
                    "总正确率（综合均分 / 全部计划题）",
                    f"{fmt_pct(acc['overall_mean_score_planned_percent'])} "
                    f"({fmt_num(acc['overall_mean_score_planned'], digits=4)})",
                ],
                [
                    "对错题正确率（答对 / 对错题总数）",
                    f"{acc['binary_correct']} / {acc['binary_total']} "
                    f"({fmt_pct(acc['binary_accuracy_percent'])})",
                ],
                [
                    "按点打分题均分（如 BEAM）",
                    f"{fmt_num(acc['continuous_mean_score'], digits=4)} "
                    f"({acc['continuous_count']} 题)",
                ],
            ],
        ),
    ]
    if len(acc.get("by_cutoff") or []) > 1:
        lines.extend(
            [
                "",
                "### 按检索深度汇总",
                "",
                *md_table(
                    [
                        "检索深度",
                        "完成 / 计划",
                        "综合均分（总正确率）",
                        "对错题正确率",
                        "按点打分均分",
                    ],
                    [
                        [
                            f"Top {r['top_k']}",
                            f"{r['succeeded_questions']}/{r['planned_questions']}",
                            fmt_pct(r["overall_mean_score_percent"]),
                            f"{r['binary_correct']}/{r['binary_total']} "
                            f"({fmt_pct(r['binary_accuracy_percent'])})",
                            fmt_num(r["continuous_mean_score"], digits=4),
                        ]
                        for r in acc["by_cutoff"]
                    ],
                ),
            ]
        )
    lines.extend(
        [
            "",
            "### 按数据集评分汇总",
            "",
            *md_table(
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
            ),
        ]
    )
    diag_sum = as_dict(s3.get("failure_diagnosis_summary"))
    if diag_sum.get("failed_or_imperfect_count") or diag_sum.get("gold_annotated_count"):
        rec_s = fmt_pct(diag_sum.get("evidence_recall_at_k_percent"))
        full_hit = diag_sum.get("gold_full_hit_count", 0)
        ann_cnt = diag_sum.get("gold_annotated_count", 0)
        recall_note = (
            f"金标证据 Top {s3['primary_cutoff']} 召回率：**{rec_s}**"
            f"（完全命中 {full_hit}/{ann_cnt} 题）"
            if ann_cnt
            else "当前样本集无金标证据标注"
        )
        fail_cnt = diag_sum.get("failed_or_imperfect_count", 0)
        lines.extend(
            [
                "",
                "### 错题根因分布",
                "",
                f"> 主评 Top {s3['primary_cutoff']} 共 {fail_cnt} 道未满分/错题 · {recall_note}",
                "",
            ]
        )
        if diag_sum.get("by_category"):
            lines.extend(
                md_table(
                    ["错因类别", "题数", "占错题比例", "涉及题目 ID"],
                    [
                        [
                            cat["label"],
                            cat["count"],
                            fmt_pct(cat["share_percent"]),
                            ", ".join(f"`{qid}`" for qid in cat["query_ids"][:12])
                            + (
                                f" 等共 {len(cat['query_ids'])} 题"
                                if len(cat["query_ids"]) > 12
                                else ""
                            ),
                        ]
                        for cat in diag_sum["by_category"]
                    ],
                )
            )
    detail_lines, anchored = _render_failed_question_details_md(s3["questions"])
    tok_map = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s4.get("questions") or ())
        if isinstance(r, Mapping)
    }
    dur_map = {
        (str(r["source_id"]), str(r["query_id"]), int(r["top_k"])): r
        for r in (s5.get("questions") or ())
        if isinstance(r, Mapping)
    }
    q_rows = []
    for row in s3["questions"]:
        key = (str(row["source_id"]), str(row["query_id"]), int(row["top_k"]))
        trow, drow = tok_map.get(key, {}), dur_map.get(key, {})
        diag_lbl = as_dict(row.get("diagnosis")).get("label", "—")
        q_rows.append(
            [
                row["index"],
                row["dataset_name"],
                f"`{row['query_id']}`",
                fmt_task_family(row["canonical_family"] or row["raw_family"]),
                row["top_k"],
                fmt_question_status(row["status"]),
                fmt_metric_name(row["metric_name"]),
                fmt_num(row["score"], digits=4),
                row["result_label"],
                fmt_num(row["actual_k"]),
                fmt_evidence_hit(row.get("evidence_check")),
                _fmt_md_ret_cell(drow),
                fmt_num(row_user_e2e_s(drow), digits=2),
                fmt_actual_logical(
                    tok_actual_val(trow, "query_llm_total_tokens"),
                    tok_logical_val(
                        trow, "query_llm_logical_total_tokens", "query_llm_total_tokens"
                    ),
                )
                if trow
                else "—",
                fmt_actual_logical(
                    tok_actual_val(trow, "allocated_llm_total_tokens"),
                    tok_logical_val(
                        trow, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"
                    ),
                )
                if trow
                else "—",
                f"[{diag_lbl}](#q-{row['index']})" if int(row["index"]) in anchored else diag_lbl,
                row["error"] or "—",
            ]
        )
    lines.extend(
        [
            "",
            "### 每道题统一明细（结果 + 检索耗时 + 用户 E2E + Token 实际/等效）",
            "",
            *md_table(
                [
                    "#",
                    "数据集",
                    "题目 ID",
                    "题型",
                    "Top K",
                    "状态",
                    "评分指标",
                    "得分",
                    "结果",
                    "召回条数",
                    "证据命中",
                    "检索耗时 (ms)",
                    "用户 E2E (s)",
                    "单题查询 Token（实际 / 等效）",
                    "单题均摊总 Token（实际 / 等效）",
                    "错因定位",
                    "错误",
                ],
                q_rows,
            ),
            *detail_lines,
        ]
    )
    return lines


def render_daily_report_markdown(report: Mapping[str, Any]) -> str:
    """Render the 6-section Markdown daily evaluation report."""
    doc = normalize_daily_report(report)
    lines = [
        *_render_s1_s2_md(doc),
        *_render_s3_md(
            doc["3_question_results_and_accuracy"],
            doc["4_question_token_usage_by_stage"],
            doc["5_question_duration_by_stage"],
        ),
        *render_s4_s5_s6_md(
            doc["4_question_token_usage_by_stage"],
            doc["5_question_duration_by_stage"],
            doc["6_cache_hit_rate_stats"],
        ),
    ]
    return "\n".join(lines)


__all__ = ["render_daily_report_markdown"]
