"""Orchestration facade for the 6-section single-subject daily evaluation report."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text
from mem_eval_workbench.reporting.aggregator import build_daily_report
from mem_eval_workbench.reporting.competitor_collector import collect_competitor_run
from mem_eval_workbench.reporting.config_view import CONFIG_FILENAME, render_report_config
from mem_eval_workbench.reporting.html import render_daily_report_html
from mem_eval_workbench.reporting.markdown import render_daily_report_markdown
from mem_eval_workbench.reporting.migrations import DAILY_REPORT_SCHEMA_VERSION
from mem_eval_workbench.reporting.report_collectors import (
    collect_agent_memory_run,
    detect_subject_type,
    is_canonical_run_dir,
)
from mem_eval_workbench.reporting.report_diagnostics import (
    DAILY_REPORT_KIND,
    FINE_STAGES,
    REPORT_FILENAMES,
    STAGE_TO_PHASE,
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    TelemetryEvent,
)
from mem_eval_workbench.reporting.report_io import safe_read_json
from mem_eval_workbench.reporting.theme import (
    DATASET_LABELS,
    TASK_FAMILY_LABELS,
    sanitize_json_value,
)


def write_daily_report(
    report: Mapping[str, Any],
    output_dir: str | Path,
) -> dict[str, str]:
    """Atomically write JSON, Markdown, read-only config snapshot, and HTML reports."""
    root = Path(output_dir)
    json_path = root / REPORT_FILENAMES[0]
    md_path = root / REPORT_FILENAMES[1]
    html_path = root / REPORT_FILENAMES[2]
    config_path = root / CONFIG_FILENAME
    atomic_write_text(
        json_path,
        json.dumps(sanitize_json_value(report), ensure_ascii=False, indent=2, allow_nan=False)
        + "\n",
        mode=0o644,
    )
    atomic_write_text(md_path, render_daily_report_markdown(report), mode=0o644)
    atomic_write_text(config_path, render_report_config(report, root), mode=0o644)
    atomic_write_text(html_path, render_daily_report_html(report), mode=0o644)
    return {
        "json_path": str(json_path.resolve()),
        "markdown_path": str(md_path.resolve()),
        "html_path": str(html_path.resolve()),
        "config_path": str(config_path.resolve()),
    }


def generate_report_for_run(
    run_dir: str | Path,
    *,
    include: Sequence[str | Path] = (),
    frozen_dir: str | Path | None = None,
    subject_type: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Collect run artifacts, build fixed-format report, and atomically write JSON/MD/HTML."""
    root = Path(run_dir).resolve()
    is_canonical = is_canonical_run_dir(root)
    has_legacy_scores = (root / "scores").is_dir()
    kind = subject_type or detect_subject_type(root)
    if is_canonical and not has_legacy_scores:
        data = collect_agent_memory_run(root, include=include)
    elif kind == "competitor":
        data = collect_competitor_run(root, frozen_dir=frozen_dir)
    else:
        data = collect_agent_memory_run(root, include=include)
    suite_path = root.parent / ".console-suite" / "suite.json"
    origin = {}
    metadata = safe_read_json(suite_path)
    if isinstance(metadata, dict):
        origin = {k: str(metadata[k]) for k in ("routine_plan", "trigger_source") if k in metadata}
    report = build_daily_report(data, origin=origin)
    paths = write_daily_report(report, root)
    return report, paths


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for single-subject daily report generation."""
    parser = argparse.ArgumentParser(
        description="Build the 6-section single-subject daily evaluation report (JSON/MD/HTML)."
    )
    parser.add_argument("run_dir", type=Path, help="Run directory for one subject.")
    parser.add_argument(
        "--include", action="append", type=Path, default=[], help="Extra recovery attempt dir."
    )
    parser.add_argument(
        "--frozen-dir", type=Path, default=None, help="Frozen canonical fixtures directory."
    )
    parser.add_argument("--subject-type", choices=("agent_memory", "competitor"), default=None)
    args = parser.parse_args(argv)
    report, paths = generate_report_for_run(
        args.run_dir,
        include=args.include,
        frozen_dir=args.frozen_dir,
        subject_type=args.subject_type,
    )
    acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
    print(
        json.dumps(
            {
                "subject": report["1_test_subject"]["subject_name"],
                "config_group": report["2_config_group"]["config_group"],
                "overall_mean_score_percent": acc["overall_mean_score_percent"],
                "binary_accuracy_percent": acc["binary_accuracy_percent"],
                "llm_cache_hit_rate_percent": report["6_cache_hit_rate_stats"]["llm_cache"][
                    "hit_rate_percent"
                ],
                "embedding_cache_hit_rate_percent": report["6_cache_hit_rate_stats"][
                    "embedding_cache"
                ]["item_hit_rate_percent"],
                "paths": paths,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


__all__ = [
    "DAILY_REPORT_KIND",
    "DAILY_REPORT_SCHEMA_VERSION",
    "DATASET_LABELS",
    "FINE_STAGES",
    "REPORT_FILENAMES",
    "STAGE_TO_PHASE",
    "TASK_FAMILY_LABELS",
    "CutoffOutcome",
    "HistoryInfo",
    "QuestionInfo",
    "SubjectRunData",
    "TelemetryEvent",
    "build_daily_report",
    "collect_agent_memory_run",
    "collect_competitor_run",
    "detect_subject_type",
    "generate_report_for_run",
    "main",
    "render_daily_report_html",
    "render_daily_report_markdown",
    "write_daily_report",
]
