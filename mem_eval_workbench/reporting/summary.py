"""Orchestration facade for daily multi-subject comparison & task comparison reports."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text
from mem_eval_workbench.reporting.migrations import DAILY_SUMMARY_SCHEMA_VERSION
from mem_eval_workbench.reporting.summary_builder import (
    DAILY_SUMMARY_KIND,
    REPORT_HTML_NAME,
    REPORT_JSON_NAME,
    REPORT_MD_NAME,
    SUMMARY_FILENAMES,
    LoadedSubjectReport,
    build_daily_summary,
    build_task_comparison,
    collect_date_subject_reports,
)
from mem_eval_workbench.reporting.summary_html import render_daily_summary_html
from mem_eval_workbench.reporting.summary_md import render_daily_summary_markdown
from mem_eval_workbench.reporting.theme import sanitize_json_value


def write_daily_summary(
    summary: Mapping[str, Any],
    date_dir: str | Path,
) -> dict[str, str]:
    """Atomically write daily summary JSON, Markdown, and HTML artifacts."""
    root = Path(date_dir).resolve()
    json_path = root / SUMMARY_FILENAMES[0]
    md_path = root / SUMMARY_FILENAMES[1]
    html_path = root / SUMMARY_FILENAMES[2]
    atomic_write_text(
        json_path,
        json.dumps(sanitize_json_value(summary), ensure_ascii=False, indent=2, allow_nan=False)
        + "\n",
        mode=0o644,
    )
    atomic_write_text(md_path, render_daily_summary_markdown(summary), mode=0o644)
    atomic_write_text(html_path, render_daily_summary_html(summary), mode=0o644)
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
        "html_path": str(html_path.resolve()),
    }


def generate_daily_summary(
    date_dir: str | Path,
    *,
    run_date: str | None = None,
    generated_at: str | None = None,
    include_all_runs: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Collect subject reports in ``date_dir``, build summary, and write JSON/MD/HTML."""
    root = Path(date_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Date directory does not exist: {root}")
    summary = build_daily_summary(
        root,
        run_date=run_date,
        generated_at=generated_at,
        include_all_runs=include_all_runs,
    )
    paths = write_daily_summary(summary, root)
    return summary, paths


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for daily multi-subject comparison summary generation."""
    parser = argparse.ArgumentParser(
        description="Generate daily multi-subject comparison summary (JSON/MD/HTML)."
    )
    parser.add_argument("date_dir", type=Path, help="Date directory containing subject reports.")
    parser.add_argument("--run-date", default=None, help="Override run date label")
    parser.add_argument(
        "--include-all-runs",
        action="store_true",
        help="Include all same-day historical/incomplete runs in main tables",
    )
    args = parser.parse_args(argv)
    if not args.date_dir.is_dir():
        print(f"Error: date directory does not exist: {args.date_dir.resolve()}", file=sys.stderr)
        return 2
    summary, paths = generate_daily_summary(
        args.date_dir,
        run_date=args.run_date,
        include_all_runs=args.include_all_runs,
    )
    print(
        json.dumps(
            {
                "run_date": summary["run_date"],
                "total_subject_runs": summary["total_subject_runs"],
                "active_subject_runs": summary["active_subject_runs"],
                "archived_subject_runs": summary["archived_subject_runs"],
                "selection_group_count": summary["selection_group_count"],
                "paths": paths,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


__all__ = [
    "DAILY_SUMMARY_KIND",
    "DAILY_SUMMARY_SCHEMA_VERSION",
    "REPORT_HTML_NAME",
    "REPORT_JSON_NAME",
    "REPORT_MD_NAME",
    "SUMMARY_FILENAMES",
    "LoadedSubjectReport",
    "build_daily_summary",
    "build_task_comparison",
    "collect_date_subject_reports",
    "generate_daily_summary",
    "main",
    "render_daily_summary_html",
    "render_daily_summary_markdown",
    "write_daily_summary",
]
