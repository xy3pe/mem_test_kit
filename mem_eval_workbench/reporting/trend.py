"""Public facade for cross-day evaluation trend reporting."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text, ensure_readable_dir
from mem_eval.metrics import failure_diagnosis
from mem_eval_workbench.reporting.assets import load_report_asset
from mem_eval_workbench.reporting.migrations import DAILY_TREND_SCHEMA_VERSION
from mem_eval_workbench.reporting.theme import sanitize_json_value
from mem_eval_workbench.reporting.trend_builder import (
    build_daily_trend,
    build_period_trend,
    render_daily_trend_markdown,
)
from mem_eval_workbench.reporting.trend_html import render_daily_trend_html

_TREND_RENDER_MODULES = (
    "trend_builder.py",
    "trend_html.py",
    "trend_order.py",
    "theme.py",
    "migrations.py",
    "formatters.py",
)
_TREND_ASSET_NAMES = (
    "daily_trend.css",
    "daily_trend.js",
    "trend_chart.js",
    "trend_embed_init.js",
    "report_theme.css",
    "theme_init.js",
    "theme_toggle.js",
)


def _build_trend_render_fingerprint() -> str:
    digest = hashlib.sha256()
    here = Path(__file__).resolve()
    paths = [here.with_name(name) for name in _TREND_RENDER_MODULES]
    diag_file = getattr(failure_diagnosis, "__file__", None)
    if diag_file:
        paths.append(Path(diag_file))
    for path in paths:
        with suppress(OSError):
            digest.update(path.read_bytes())
    for asset_name in _TREND_ASSET_NAMES:
        digest.update(load_report_asset(asset_name).encode("utf-8"))
    return digest.hexdigest()[:12]


TREND_RENDER_FINGERPRINT = _build_trend_render_fingerprint()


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
    "TREND_RENDER_FINGERPRINT",
    "build_daily_trend",
    "build_period_trend",
    "render_daily_trend_html",
    "render_daily_trend_markdown",
    "write_daily_trend",
]
