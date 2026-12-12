"""Public facade for paired two-run diff and regression gate reporting."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text, ensure_readable_dir
from mem_eval_workbench.reporting.diff_builder import (
    REPORT_JSON_NAME,
    DiffOptions,
    build_regression_webhook_payload,
    diff_runs,
)
from mem_eval_workbench.reporting.diff_html import (
    DiffHtmlOptions,
    render_daily_diff_html,
)
from mem_eval_workbench.reporting.diff_md import render_daily_diff_markdown
from mem_eval_workbench.reporting.migrations import DAILY_DIFF_SCHEMA_VERSION
from mem_eval_workbench.reporting.theme import sanitize_json_value


def write_daily_diff(
    diff_doc: Mapping[str, Any],
    out_dir: str | Path,
    *,
    stem: str = "daily-diff",
) -> dict[str, str]:
    """Write paired diff JSON, Markdown, and HTML atomically with 0o644 permissions."""
    root = Path(out_dir).resolve()
    ensure_readable_dir(root)
    json_path = root / f"{stem}.json"
    md_path = root / f"{stem}.md"
    html_path = root / f"{stem}.html"
    atomic_write_text(
        json_path,
        json.dumps(sanitize_json_value(diff_doc), ensure_ascii=False, indent=2, allow_nan=False)
        + "\n",
        mode=0o644,
    )
    atomic_write_text(md_path, render_daily_diff_markdown(diff_doc), mode=0o644)
    atomic_write_text(html_path, render_daily_diff_html(diff_doc), mode=0o644)
    return {"json_path": str(json_path), "markdown_path": str(md_path), "html_path": str(html_path)}


__all__ = [
    "DAILY_DIFF_SCHEMA_VERSION",
    "DiffHtmlOptions",
    "DiffOptions",
    "REPORT_JSON_NAME",
    "build_regression_webhook_payload",
    "diff_runs",
    "render_daily_diff_html",
    "render_daily_diff_markdown",
    "write_daily_diff",
]
