"""Multi-target daily summary and two-task comparison builder."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.hashing import canonical_sha256
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.reporting.migrations import DAILY_SUMMARY_SCHEMA_VERSION
from mem_eval_workbench.reporting.summary_groups import build_selection_group
from mem_eval_workbench.reporting.summary_loader import (
    REPORT_HTML_NAME,
    REPORT_JSON_NAME,
    REPORT_MD_NAME,
    LoadedSubjectReport,
    collect_date_subject_reports,
    load_previous_complete_scores,
    read_subject_report,
)

DAILY_SUMMARY_KIND = "daily_multi_subject_summary_report"
SUMMARY_FILENAMES: tuple[str, ...] = (
    "daily-summary.json",
    "daily-summary.md",
    "daily-summary.html",
)
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")


@dataclass(frozen=True)
class _AssemblyContext:
    resolved_date: str
    now_iso: str
    date_dir: str
    include_all_runs: bool
    compared: tuple[dict[str, str], ...] = ()


def _assemble_summary(
    loaded: Sequence[LoadedSubjectReport],
    skipped: Sequence[dict[str, str]],
    prev_scores: Mapping[tuple[str, str, str], float],
    ctx: _AssemblyContext,
) -> dict[str, Any]:
    grouped: dict[str, list[LoadedSubjectReport]] = defaultdict(list)
    split_digest = (
        bool(ctx.compared)
        and loaded[0].selection_key == loaded[1].selection_key
        and loaded[0].selection_digest != loaded[1].selection_digest
    )
    split_cutoff = (
        bool(ctx.compared)
        and loaded[0].selection_key == loaded[1].selection_key
        and loaded[0].primary_cutoff != loaded[1].primary_cutoff
    )
    for item in loaded:
        gkey = item.selection_key
        if split_digest:
            gkey += " · " + (item.selection_digest or "无样本摘要")
        if split_cutoff:
            gkey += f" · Top {item.primary_cutoff}"
        grouped[gkey].append(item)

    def _group_order(key: str) -> tuple[int, str]:
        if key == "daily-v1":
            return (0, key)
        return (1, key) if key.startswith("daily") else (2, key)

    groups = [
        build_selection_group(
            sel_key,
            grouped[sel_key],
            prev_scores,
            include_all_runs=ctx.include_all_runs,
            first_is_baseline=bool(ctx.compared),
        )
        for sel_key in sorted(grouped, key=_group_order)
    ]
    summary: dict[str, Any] = {
        "schema_version": DAILY_SUMMARY_SCHEMA_VERSION,
        "report_kind": DAILY_SUMMARY_KIND,
        "run_date": ctx.resolved_date,
        "generated_at": ctx.now_iso,
        "date_dir": ctx.date_dir,
        "total_subject_runs": len(loaded),
        "active_subject_runs": sum(g["subject_count"] for g in groups),
        "archived_subject_runs": sum(len(g.get("historical_runs") or ()) for g in groups),
        "selection_group_count": len(groups),
        "skipped_runs": list(skipped),
        "selection_groups": groups,
    }
    if ctx.compared:
        summary["compared_tasks"] = list(ctx.compared)
        if split_cutoff:
            summary["compared_cutoff_mismatch"] = True
    summary["summary_content_sha256"] = canonical_sha256(summary)
    return summary


def build_daily_summary(
    date_dir: str | Path,
    *,
    run_date: str | None = None,
    generated_at: str | None = None,
    include_all_runs: bool = False,
) -> dict[str, Any]:
    """Build the canonical daily multi-subject comparison summary for one date directory."""
    root = Path(date_dir).resolve()
    resolved_date = run_date or root.name
    now_iso = generated_at or datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    loaded, skipped = collect_date_subject_reports(root)
    prev_scores = (
        load_previous_complete_scores(root.parent, before_date=resolved_date)
        if _DATE_DIR_RE.match(resolved_date)
        else {}
    )
    return _assemble_summary(
        loaded,
        skipped,
        prev_scores,
        _AssemblyContext(resolved_date, now_iso, str(root), include_all_runs),
    )


def build_task_comparison(tasks: Sequence[tuple[str, str, Path]]) -> dict[str, Any]:
    """Compare two explicitly selected task reports in selection order."""
    if len(tasks) != 2 or tasks[0][0] == tasks[1][0]:
        raise ValueError("请选择两个不同的任务")
    loaded: list[LoadedSubjectReport] = []
    compared: list[dict[str, str]] = []
    for (ident, name, directory), role in zip(tasks, ("基线", "对照"), strict=True):
        if not re.fullmatch(r"[a-f0-9]{32}", ident):
            raise ValueError("无效的任务 ID")
        report = read_subject_report(directory, ident)
        if not report.report_html:
            raise FileNotFoundError("任务尚未生成报告")
        loaded.append(
            replace(
                report,
                label=f"{role} · {report.label}",
                report_html="/reports/" + report.report_html,
                report_json="/reports/" + report.report_json,
                report_md="/reports/" + report.report_md if report.report_md else None,
            )
        )
        compared.append({"id": ident, "name": name, "role": role})
    dates = [str(r.report["1_test_subject"].get("run_date") or r.sort_ts[:10]) for r in loaded]
    now_iso = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    return _assemble_summary(
        loaded,
        [],
        {},
        _AssemblyContext(" / ".join(dict.fromkeys(dates)), now_iso, "", True, tuple(compared)),
    )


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
]
