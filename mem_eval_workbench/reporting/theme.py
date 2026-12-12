"""Unified zero-CDN design system and micro-visualization helpers for HTML reports.

All CSS and JavaScript assets are loaded from ``reporting/assets/`` via ``assets.py``
so zero inline stylesheet or script blobs live in Python modules.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from mem_eval_workbench.reporting.assets import (
    daily_question_layout_html,
    report_theme_css,
    theme_init_script,
    theme_toggle_script,
)

_SAFE_CSS_COLOR_RE = re.compile(r"^[#a-zA-Z0-9(),.%_\s-]+$")

DAILY_QUESTION_LAYOUT: str = daily_question_layout_html()
THEME_INIT_SCRIPT: str = theme_init_script()
THEME_TOGGLE_SCRIPT: str = theme_toggle_script()
REPORT_THEME_CSS: str = report_theme_css()

DATASET_LABELS: dict[str, str] = {
    "beam": "BEAM",
    "locomo_refined": "LoCoMo Refined",
    "longmemeval": "LongMemEval",
    "personamem": "PersonaMem",
    "evermembench": "EverMemBench",
    "halumem": "HaluMem",
    "perltqa_zh": "PerLTQA 中文",
    "timlmembench_zh": "TimlMemBench 中文",
    "lifebench_zh": "LifeBench 中文",
    "groupmembench": "GroupMemBench",
}

TASK_FAMILY_LABELS: dict[str, str] = {
    "single_fact_recall": "单事实召回",
    "multi_fact_synthesis": "多事实综合",
    "multi_hop_synthesis": "多事实综合",
    "inferential_reasoning": "推理判断",
    "temporal_reasoning": "时序推理",
    "knowledge_update": "知识更新",
    "preference_personalization": "偏好与个性化",
    "ownership_attribution": "归属辨别",
    "abstention": "拒答（信息不足）",
    "contradiction_resolution": "矛盾消解",
    "forget_compliance": "遗忘指令遵循",
    "sensitive_protection": "敏感信息保护",
    "instruction_compliance": "指令遵循",
    "instruction_following": "指令遵循",
    "event_ordering": "事件排序",
    "summarization": "摘要总结",
}


def sanitize_json_value(value: Any) -> Any:
    """Recursively replace non-finite float values (NaN/Inf) with None for strict JSON."""
    if value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(v) for v in value]
    return value


def safe_json_for_script(obj: Any) -> str:
    """Serialize ``obj`` for safe embedding inside an HTML ``<script>`` tag."""
    return (
        json.dumps(
            sanitize_json_value(obj),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def encode_table_rows(records: Sequence[Mapping[str, Any]]) -> str:
    """Store repeated markup once per table. Values are already HTML-escaped by renderers."""
    tags: dict[str, int] = {}

    def segments(markup: str) -> list[str | int]:
        chunks: list[str | int] = []
        for part in re.split(r"(<[^>]+>)", markup):
            if part.startswith("<"):
                chunks.append(tags.setdefault(part, len(tags)))
            elif part:
                chunks.append(part)
        return chunks

    rows = [
        {
            key: segments(value) if key in {"row", "html", "detail"} else value
            for key, value in item.items()
        }
        for item in records
    ]
    return safe_json_for_script({"tags": list(tags), "rows": rows})


def render_topbar_html(
    *,
    breadcrumbs: Sequence[tuple[str, str | None]],
    badges: Sequence[tuple[str, str]] = (),
) -> str:
    """Render the unified sticky topbar with breadcrumbs, status pills, and theme toggle."""
    crumb_parts: list[str] = []
    for idx, (label, href) in enumerate(breadcrumbs):
        if idx > 0:
            crumb_parts.append('<span class="sep">/</span>')
        if href:
            crumb_parts.append(f'<a href="{escape(href)}">{escape(label)}</a>')
        else:
            crumb_parts.append(f'<span class="crumb-cur">{escape(label)}</span>')

    badge_parts = [
        f'<span class="badge {escape(tone)}">{escape(text)}</span>' for text, tone in badges if text
    ]
    badge_parts.append(
        '<button type="button" id="theme-toggle" class="theme-btn" '
        'aria-label="切换深浅色主题">深色模式</button>'
    )
    return (
        '<div class="topbar"><div class="topbar-inner">'
        f'<div class="breadcrumbs">{"".join(crumb_parts)}</div>'
        f'<div class="topbar-right">{"".join(badge_parts)}</div>'
        "</div></div>"
    )


def render_score_bar_html(pct: Any, *, text: str | None = None) -> str:
    """Render a compact percentage value paired with a semantic inline progress bar."""
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(float(pct)):
        return f'<span class="muted">{escape(text or "—")}</span>'
    val = float(pct)
    clamped = max(0.0, min(100.0, val))
    cls = "hi" if val >= 75.0 else ("mid" if val >= 45.0 else "lo")
    label = text if text is not None else f"{val:.2f}%"
    return (
        '<span class="score-cell">'
        f"<span>{escape(label)}</span>"
        '<span class="score-track" aria-hidden="true">'
        f'<span class="score-fill {cls}" style="width:{clamped:.1f}%"></span>'
        "</span>"
        "</span>"
    )


def render_delta_bar_html(
    delta_pct: Any,
    *,
    max_abs: float = 25.0,
    lower_is_better: bool = False,
    unit: str = "%",
    digits: int = 2,
) -> str:
    """Render a centered diverging delta bar paired with a signed semantic badge."""
    if (
        isinstance(delta_pct, bool)
        or not isinstance(delta_pct, (int, float))
        or not math.isfinite(float(delta_pct))
    ):
        return '<span class="badge neutral">—</span>'
    val = float(delta_pct)
    fmt = f"{{:.{digits}f}}{unit}"
    if abs(val) <= 1e-6:
        return (
            '<span class="delta-cell">'
            '<span class="delta-track" aria-hidden="true"></span>'
            f'<span class="badge neutral">{escape(fmt.format(0.0))}</span>'
            "</span>"
        )
    span = max(3.0, min(50.0, (abs(val) / max(1.0, float(max_abs))) * 50.0))
    improved = (val < 0) if lower_is_better else (val > 0)
    sign_str = f"+{fmt.format(val)}" if val > 0 else fmt.format(val)
    bar_cls = "neg" if val < 0 else "pos"
    bar_color = "var(--pass-bar)" if improved else "var(--fail-bar)"
    badge_cls = "pass" if improved else "fail"
    bar_html = (
        f'<span class="delta-fill {bar_cls}" '
        f'style="width:{span:.1f}%;background:{bar_color}"></span>'
    )
    badge = f'<span class="badge {badge_cls}">{escape(sign_str)}</span>'
    return (
        '<span class="delta-cell">'
        f'<span class="delta-track" aria-hidden="true">{bar_html}</span>'
        f"{badge}"
        "</span>"
    )


def _valid_stacked_segments(
    segments: Sequence[Mapping[str, Any]],
) -> list[tuple[Mapping[str, Any], float]]:
    valid: list[tuple[Mapping[str, Any], float]] = []
    for seg in segments:
        raw = seg.get("value")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        val = float(raw)
        if math.isfinite(val) and val > 0:
            valid.append((seg, val))
    return valid


def _safe_css_color(raw: Any) -> str:
    color = str(raw or "").strip()
    if color and _SAFE_CSS_COLOR_RE.fullmatch(color):
        return color
    return "var(--accent)"


def render_stacked_bar_html(
    segments: Sequence[Mapping[str, Any]],
    *,
    title: str = "",
    subtitle: str = "",
) -> str:
    """Render a 100% stacked proportion bar with legend."""
    valid_segments = _valid_stacked_segments(segments)
    total = sum(val for _, val in valid_segments)
    if total <= 0:
        return ""
    bar_parts: list[str] = []
    legend_parts: list[str] = []
    for seg, val in valid_segments:
        pct = val * 100.0 / total
        color = _safe_css_color(seg.get("color"))
        label = str(seg.get("label") or "")
        display = seg.get("display")
        if display is not None and str(display) != "":
            count_txt = str(display)
        else:
            count_txt = f"{int(val)}" if val.is_integer() else f"{val:.1f}"
        tip = f"{label}: {count_txt} ({pct:.1f}%)"
        bar_parts.append(
            f'<span class="stacked-seg" style="width:{pct:.2f}%;background:{escape(color)}" '
            f'title="{escape(tip)}"></span>'
        )
        legend_parts.append(
            '<span class="stacked-item">'
            f'<span class="stacked-dot" style="background:{escape(color)}"></span>'
            f"<span>{escape(label)}</span>"
            f"<strong>{escape(count_txt)}</strong>"
            f'<span class="muted">({pct:.1f}%)</span>'
            "</span>"
        )
    head_html = (
        f'<div class="stacked-head"><strong>{escape(title)}</strong>'
        f"<span>{escape(subtitle)}</span></div>"
        if (title or subtitle)
        else ""
    )
    return (
        '<div class="stacked-wrap">'
        f"{head_html}"
        f'<div class="stacked-bar">{"".join(bar_parts)}</div>'
        f'<div class="stacked-legend">{"".join(legend_parts)}</div>'
        "</div>"
    )


__all__ = [
    "DAILY_QUESTION_LAYOUT",
    "DATASET_LABELS",
    "REPORT_THEME_CSS",
    "TASK_FAMILY_LABELS",
    "THEME_INIT_SCRIPT",
    "THEME_TOGGLE_SCRIPT",
    "render_delta_bar_html",
    "render_score_bar_html",
    "render_stacked_bar_html",
    "render_topbar_html",
    "safe_json_for_script",
    "sanitize_json_value",
]
