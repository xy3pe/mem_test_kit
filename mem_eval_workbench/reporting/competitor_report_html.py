"""HTML renderer for offline multi-system competitor comparison reports."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from mem_eval_workbench.reporting.assets import load_report_asset

SYSTEMS = ("Agent Memory", "Resurface", "mnemotree")
K_VALUES = (10, 20, 50, 100, 200)
DATASETS = {
    "beam": "BEAM",
    "locomo_refined": "LoCoMo Refined",
    "longmemeval": "LongMemEval",
    "personamem": "PersonaMem",
}
PHASES = {"history": "灌历史", "retrieval": "检索", "answer": "作答", "judge": "判分"}
REPOS = {"Resurface": "lilysttail/Resurface", "mnemotree": "kurcontko/mnemotree"}
_SSN_RE = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")


def redact_ssn(value: str | None) -> str:
    """Mask US SSN patterns in sample text or model outputs."""
    return _SSN_RE.sub("•••-••-••••", value or "")


def _fmt_cell(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.3f}".rstrip("0").rstrip(".")
    return escape(str(value))


def _render_table(head: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    thead = "".join(f'<th scope="col">{escape(col)}</th>' for col in head)
    tbody = "".join(
        "<tr>" + "".join(f"<td>{_fmt_cell(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    return (
        f'<div class="scroll"><table><thead><tr>{thead}</tr></thead>'
        f"<tbody>{tbody}</tbody></table></div>"
    )


def _fmt_binary(quality_row: Mapping[str, Any]) -> str:
    return (
        f"{quality_row['binary_correct']}/{quality_row['binary_count']}"
        if quality_row.get("binary_count")
        else "—"
    )


def _fmt_outcome_label(row: Mapping[str, Any]) -> str:
    if row.get("status") != "succeeded":
        return "未评分"
    if row.get("passed") is None:
        return _fmt_cell(row.get("score"))
    return "对" if row["passed"] else "错"


def _bulleted(lines: Sequence[str]) -> str:
    return "<ul>" + "".join(f"<li>{escape(redact_ssn(line))}</li>" for line in lines) + "</ul>"


def _render_question_block(q: Mapping[str, Any]) -> list[str]:
    ds_lbl = escape(DATASETS.get(q["source"], q["source"]))
    parts = [
        f'<details class="question"><summary>{ds_lbl} · {escape(q["title"])}</summary>',
        f'<small class="qid">{escape(q["query"])}</small>',
        f"<p>{escape(redact_ssn(q['question']))}</p>",
    ]
    if q.get("options"):
        corr = escape(str(q.get("correct_option") or ""))
        parts.extend(
            [
                "<h3>选项</h3>",
                _bulleted([f"{chr(65 + i)}. {v}" for i, v in enumerate(q["options"])]),
                f"<p>正确选项 <strong>{corr}</strong></p>",
            ]
        )
    parts.extend(["<h3>参考答案</h3>", _bulleted(q.get("references") or ())])
    if q.get("rubric"):
        parts.extend(["<h3>评分要点</h3>", _bulleted(q["rubric"])])
    for k in K_VALUES:
        summary_str = " / ".join(_fmt_outcome_label(q["results"][n][k]) for n in SYSTEMS)
        parts.append(f"<details><summary>Top {k}　{summary_str}</summary>")
        for name in SYSTEMS:
            row = q["results"][name][k]
            act_k = _fmt_cell(row.get("actual_k"))
            ans_txt = escape(redact_ssn(str(row.get("answer") or row.get("error") or "—")))
            rat_txt = escape(redact_ssn(str(row.get("rationale") or "—")))
            parts.extend(
                [
                    f"<h3>{escape(name)} · {_fmt_outcome_label(row)} · {act_k} 条证据</h3>",
                    f'<p class="answer">{ans_txt}</p>',
                    f'<p class="judge">{rat_txt}</p>',
                ]
            )
        parts.append("</details>")
    parts.append("</details>")
    return parts


def render_competitor_report_html(
    data: Mapping[str, Any],
    *,
    agent_report_href: str | None = None,
    frozen_report_href: str | None = None,
) -> str:
    """Render offline multi-system competitor comparison data into self-contained HTML."""
    systems = data["systems"]
    questions = data["questions"]
    base_cost = systems[SYSTEMS[0]]["llm"]["total_tokens"]
    css = load_report_asset("competitor_report.css")
    parts = [
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>八题记忆评测 · 三个工程对比</title><style>{css}</style><main>",
        "<header><small>Daily 评测 · 竞品横向对比</small><h1>八道题，三套记忆工程</h1>",
        "<p>同一批历史、问题和评分协议。从原生记忆库检索证据，再用同一模型作答。</p></header>",
        '<nav><a href="#cost">总览</a><a href="#accuracy">逐题对照</a>'
        '<a href="#answers">完整回答</a><a href="#stage">分阶段用量</a>'
        '<a href="#method">实验口径</a></nav>',
        '<h2 id="cost">总用量与答题表现</h2>',
    ]
    overview_rows = []
    for name, item in systems.items():
        q, tok = item["quality"], item["llm"]
        saving = (
            "基准"
            if name == SYSTEMS[0]
            else (f"{(1 - tok['total_tokens'] / base_cost) * 100:.1f}%" if base_cost else "—")
        )
        overview_rows.append(
            [
                name,
                f"{q['succeeded']}/{q['planned']}",
                _fmt_binary(q),
                q["beam_mean"],
                tok["upstream"],
                tok["prompt_tokens"],
                tok["completion_tokens"],
                tok["total_tokens"],
                saving,
            ]
        )
    parts.append(
        _render_table(
            [
                "工程",
                "已评分",
                "二元题正确 / 已评",
                "BEAM 均分",
                "实际 LLM 请求",
                "输入 token",
                "输出 token",
                "总 token",
                "较基准少用",
            ],
            overview_rows,
        )
    )
    parts.append("<h3>各检索深度的评分</h3>")
    k_rows = [
        [
            f"Top {k}",
            *[
                val
                for s in systems.values()
                for val in (_fmt_binary(s["quality_by_k"][k]), s["quality_by_k"][k]["beam_mean"])
            ],
        ]
        for k in K_VALUES
    ]
    parts.append(
        _render_table(
            ["深度"] + [f"{n} · {m}" for n in SYSTEMS for m in ("二元题", "BEAM 均分")], k_rows
        )
    )
    parts.append('<h2 id="accuracy">八题的逐档结果</h2>')
    parts.append(
        _render_table(
            ["测试集", "问题"] + [f"Top {k}" for k in K_VALUES],
            [
                [DATASETS.get(q["source"], q["source"]), q["title"]]
                + [
                    " / ".join(_fmt_outcome_label(q["results"][n][k]) for n in SYSTEMS)
                    for k in K_VALUES
                ]
                for q in questions
            ],
        )
    )
    parts.append('<h2 id="answers">参考答案、实际回答与判分理由</h2>')
    for q in questions:
        parts.extend(_render_question_block(q))
    parts.append('<h2 id="stage">实际 LLM 用量花在哪一步</h2>')
    phase_rows = [
        [
            title,
            *[
                sum(by_phase[phase][field] for by_phase in s["by_dataset_phase"].values())
                for s in systems.values()
                for field in ("upstream", "total_tokens")
            ],
        ]
        for phase, title in PHASES.items()
    ]
    parts.append(
        _render_table(
            ["阶段"] + [f"{n} · {v}" for n in SYSTEMS for v in ("实际请求", "token")], phase_rows
        )
    )
    parts.append('<h2 id="method">实验口径与复核</h2>')
    ev_count = sum(data.get("history_events", {}).values())
    parts.append(
        f"<p>共复用 {ev_count:,} 条历史事件，各系统从独立空记忆库灌入并按统一协议评分。</p>"
    )
    links = ['<a href="competition-metrics.json">下载明细 JSON</a>']
    if agent_report_href:
        links.append(f'<a href="{escape(agent_report_href)}">Agent Memory 完整运行</a>')
    if frozen_report_href:
        links.append(f'<a href="{escape(frozen_report_href)}">前两轮缓存对照</a>')
    for name, repo in REPOS.items():
        ref = str((systems.get(name, {}).get("identity") or {}).get("commit") or "")
        if ref:
            url = f"https://github.com/{escape(repo)}/tree/{escape(ref)}"
            links.append(f'<a href="{url}">{escape(name)} · {escape(ref[:8])}</a>')
    digest = escape(str(data.get("selection_digest") or ""))
    gen_at = escape(str(data.get("generated_at") or ""))
    parts.extend(
        [
            "<p>" + "　·　".join(links) + "</p>",
            f'<small class="qid">选题 SHA-256　{digest}<br>'
            f"生成于 {gen_at}（上海）</small></main></html>",
        ]
    )
    return "\n".join(parts)
