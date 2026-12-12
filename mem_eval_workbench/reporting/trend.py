"""Public facade for cross-day evaluation trend reporting."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text, ensure_readable_dir
from mem_eval_workbench.reporting.migrations import DAILY_TREND_SCHEMA_VERSION
from mem_eval_workbench.reporting.theme import sanitize_json_value
from mem_eval_workbench.reporting.trend_builder import (
    build_daily_trend,
    build_period_trend,
    render_daily_trend_markdown,
)
from mem_eval_workbench.reporting.trend_html import render_daily_trend_html


def write_daily_trend(
    trend: Mapping[str, Any],
    out_dir: str | Path,
    *,
    stem: str = "daily-trend",
) -> dict[str, str]:
    """Write trend JSON, Markdown, and HTML atomically with 0o644 permissions."""
    root = Path(out_dir).resolve()
    ensure_readable_dir(root)
    json_path = root / f"{stem}.json"
    md_path = root / f"{stem}.md"
    html_path = root / f"{stem}.html"
    atomic_write_text(
        json_path,
        json.dumps(sanitize_json_value(trend), ensure_ascii=False, indent=2, allow_nan=False)
        + "\n",
        mode=0o644,
    )
    atomic_write_text(md_path, render_daily_trend_markdown(trend), mode=0o644)
    atomic_write_text(html_path, render_daily_trend_html(trend), mode=0o644)
    return {"json_path": str(json_path), "markdown_path": str(md_path), "html_path": str(html_path)}


__all__ = [
    "DAILY_TREND_SCHEMA_VERSION",
    "build_daily_trend",
    "build_period_trend",
    "render_daily_trend_html",
    "render_daily_trend_markdown",
    "write_daily_trend",
]
