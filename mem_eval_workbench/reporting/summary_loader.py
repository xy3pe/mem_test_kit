"""Subject report loading, chronological previous-score lookup, and run partitioning."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.reporting.formatters import (
    as_dict,
    is_strict_int,
    is_strict_number,
)
from mem_eval_workbench.reporting.migrations import (
    is_report_official_main,
    is_smoke_run,
    validate_daily_report_sections,
)

REPORT_JSON_NAME = "daily_eval_report.json"
REPORT_MD_NAME = "daily_eval_report.md"
REPORT_HTML_NAME = "daily_eval_report.html"
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")


@dataclass(frozen=True)
class LoadedSubjectReport:
    """Validated metadata and raw document for one single-subject report."""

    run_dir_rel: str
    label: str
    subject_id: str
    subject_name: str
    subject_type: str
    config_group: str
    selection_key: str
    selection_digest: str
    primary_cutoff: int
    report: Mapping[str, Any]
    report_json: str
    report_md: str | None
    report_html: str | None
    sort_ts: str = ""
    is_complete: bool = False


def safe_rank(value: Any, fallback: int) -> int:
    """Coerce a positive integer rank or return ``fallback``."""
    if isinstance(value, bool) or value is None:
        return fallback
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 1.0:
        return int(round(value))
    try:
        parsed = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed > 0 else fallback


def normalize_selection_key(s1: Mapping[str, Any]) -> str:
    """Return normalized selection_key string, falling back to ``'unknown'``."""
    raw = as_dict(s1.get("selection")).get("selection_key")
    text = str(raw).strip() if raw not in (None, "") else ""
    return text or "unknown"


def is_complete_acc(acc: Mapping[str, Any]) -> bool:
    """Return True when planned > 0 and succeeded == planned."""
    planned = acc.get("planned_questions")
    succeeded = acc.get("succeeded_questions")
    return (
        is_strict_int(planned) and is_strict_int(succeeded) and planned > 0 and succeeded == planned
    )


def scores_equal(a: float | None, b: float | None) -> bool:
    """Compare two optional floating-point scores within 1e-6 tolerance."""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= 1e-6


def run_sort_key(item: LoadedSubjectReport) -> tuple[int, int, str, str, str]:
    """Stable display order: agent_memory baseline first, then other subjects."""
    is_comp = 0 if item.subject_type == "agent_memory" else 1
    is_base = 0 if "baseline" in item.config_group.lower() else 1
    return (is_comp, is_base, item.subject_id, item.config_group, item.run_dir_rel)


def _extract_prev_score_candidate(
    date_name: str, run_dir: Path
) -> tuple[tuple[str, str, str], tuple[str, str, str], float] | None:
    json_path = run_dir / REPORT_JSON_NAME
    if not json_path.is_file():
        return None
    try:
        doc = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            return None
        s1, s2 = doc["1_test_subject"], doc["2_config_group"]
        s3 = doc["3_question_results_and_accuracy"]
        acc = s3["overall_accuracy"] if isinstance(s3, dict) else None
        if not isinstance(s1, dict) or not isinstance(s2, dict) or not isinstance(acc, dict):
            return None
        score = acc.get("overall_mean_score_percent")
        if not (is_complete_acc(acc) and is_strict_number(score)):
            return None
        if not is_report_official_main(s1):
            return None
        sel_key = normalize_selection_key(s1)
        if is_smoke_run(
            selection_key=sel_key,
            run_dir_name=run_dir.name,
            planned_questions=acc.get("planned_questions"),
            subject_section=s1,
        ):
            return None
        mtime_iso = datetime.fromtimestamp(json_path.stat().st_mtime, tz=SHANGHAI_TZ).isoformat(
            timespec="seconds"
        )
        sort_ts = str(s1.get("started_at") or doc.get("generated_at") or mtime_iso)
        group_key = (
            str(s1.get("subject_id") or "").strip() or "unknown",
            str(s2.get("config_group") or "").strip() or "default",
            sel_key,
        )
        return ((date_name, sort_ts, run_dir.name), group_key, float(score))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def load_previous_complete_scores(
    reports_root: Path, *, before_date: str
) -> dict[tuple[str, str, str], float]:
    """Load the latest complete official non-smoke score strictly before ``before_date``."""
    candidates: list[tuple[tuple[str, str, str], tuple[str, str, str], float]] = []
    if not reports_root.is_dir():
        return {}
    before_day = before_date[:10]
    for date_dir in sorted(reports_root.iterdir()):
        if not date_dir.is_dir() or not _DATE_DIR_RE.match(date_dir.name):
            continue
        if date_dir.name[:10] >= before_day:
            continue
        for run_dir in sorted(date_dir.iterdir()):
            if not run_dir.is_dir() or run_dir.name.startswith((".", "_")):
                continue
            cand = _extract_prev_score_candidate(date_dir.name, run_dir)
            if cand is not None:
                candidates.append(cand)
    candidates.sort(key=lambda item: item[0])
    latest: dict[tuple[str, str, str], float] = {}
    for _order_key, group_key, score in candidates:
        latest[group_key] = score
    return latest


def read_subject_report(child: Path, rel: str) -> LoadedSubjectReport:
    """Validate and load a single-subject report directory."""
    json_path = child / REPORT_JSON_NAME
    doc = json.loads(json_path.read_text(encoding="utf-8"))
    validate_daily_report_sections(doc, require_s5=True)
    s1, s2 = doc["1_test_subject"], doc["2_config_group"]
    s3, s4 = doc["3_question_results_and_accuracy"], doc["4_question_token_usage_by_stage"]
    if not isinstance(s3.get("overall_accuracy"), dict):
        raise ValueError("missing or invalid 3_question_results_and_accuracy.overall_accuracy")
    if s3.get("questions") is not None and not isinstance(s3.get("questions"), list):
        raise ValueError("invalid 3_question_results_and_accuracy.questions")
    if not isinstance(s4.get("totals_by_stage"), dict):
        raise ValueError("missing or invalid 4_question_token_usage_by_stage.totals_by_stage")
    raw_pc = s3.get("primary_cutoff")
    if raw_pc is None:
        raw_pc = s2.get("primary_cutoff")
    if raw_pc is None:
        primary_cutoff = 50
    else:
        if isinstance(raw_pc, bool):
            raise ValueError("primary_cutoff must not be boolean")
        primary_cutoff = int(raw_pc)
        if primary_cutoff <= 0:
            raise ValueError("primary_cutoff must be positive")
    subject_id = str(s1.get("subject_id") or "").strip() or "unknown"
    subject_name = str(s1.get("subject_name") or "").strip() or subject_id
    subject_type = str(s1.get("subject_type") or "").strip() or "agent_memory"
    config_group = str(s2.get("config_group") or "").strip() or "default"
    sel = as_dict(s1.get("selection"))
    mtime_iso = datetime.fromtimestamp(json_path.stat().st_mtime, tz=SHANGHAI_TZ).isoformat(
        timespec="seconds"
    )
    sort_ts = str(s1.get("started_at") or doc.get("generated_at") or mtime_iso)
    return LoadedSubjectReport(
        run_dir_rel=rel,
        label=f"{subject_name} ({config_group})",
        subject_id=subject_id,
        subject_name=subject_name,
        subject_type=subject_type,
        config_group=config_group,
        selection_key=normalize_selection_key(s1),
        selection_digest=str(sel.get("selection_digest") or ""),
        primary_cutoff=primary_cutoff,
        report=doc,
        report_json=f"{rel}/{REPORT_JSON_NAME}",
        report_md=f"{rel}/{REPORT_MD_NAME}" if (child / REPORT_MD_NAME).is_file() else None,
        report_html=f"{rel}/{REPORT_HTML_NAME}" if (child / REPORT_HTML_NAME).is_file() else None,
        sort_ts=sort_ts,
        is_complete=is_complete_acc(s3["overall_accuracy"]),
    )


def _deduplicate_labels(parsed: Sequence[LoadedSubjectReport]) -> list[LoadedSubjectReport]:
    base_counts = Counter((r.subject_name, r.config_group) for r in parsed)
    used: set[str] = set()
    loaded: list[LoadedSubjectReport] = []
    for item in parsed:
        base_label = f"{item.subject_name} ({item.config_group})"
        if base_counts[(item.subject_name, item.config_group)] > 1:
            prefix = f"{item.subject_id}__{item.config_group}__"
            tag = (
                item.run_dir_rel[len(prefix) :]
                if item.run_dir_rel.startswith(prefix)
                else item.run_dir_rel
            )
            label = f"{base_label} [{tag}]"
            if label in used:
                label = f"{base_label} [{item.run_dir_rel}]"
        else:
            label = base_label
        if label in used:
            num = 2
            while f"{label} #{num}" in used:
                num += 1
            label = f"{label} #{num}"
        used.add(label)
        loaded.append(replace(item, label=label))
    return loaded


def collect_date_subject_reports(
    date_dir: Path,
) -> tuple[list[LoadedSubjectReport], list[dict[str, str]]]:
    """Load all valid subject reports inside a date directory."""
    root = date_dir.resolve()
    parsed: list[LoadedSubjectReport] = []
    skipped: list[dict[str, str]] = []
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.name.startswith((".", "_")) or not (child / REPORT_JSON_NAME).is_file():
                continue
            try:
                parsed.append(read_subject_report(child, child.name))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                skipped.append({"run_dir": child.name, "reason": f"{type(exc).__name__}: {exc}"})
    loaded = _deduplicate_labels(parsed)
    loaded.sort(key=run_sort_key)
    return loaded, skipped


def pick_baseline_run(runs: Sequence[LoadedSubjectReport]) -> LoadedSubjectReport:
    """Choose the baseline run (preferring agent_memory baseline, then any agent_memory)."""
    for r in runs:
        if r.subject_type == "agent_memory" and "baseline" in r.config_group.lower():
            return r
    for r in runs:
        if r.subject_type == "agent_memory":
            return r
    return runs[0]


def _historical_row(r: LoadedSubjectReport, reason: str) -> dict[str, Any]:
    s1 = r.report["1_test_subject"]
    s4 = r.report["4_question_token_usage_by_stage"]["totals_by_stage"]
    acc = r.report["3_question_results_and_accuracy"]["overall_accuracy"]
    return {
        "run_dir": r.run_dir_rel,
        "label": r.label,
        "subject_id": r.subject_id,
        "subject_name": r.subject_name,
        "subject_type": r.subject_type,
        "config_group": r.config_group,
        "commit": str(s1.get("commit", ""))[:12],
        "started_at": r.sort_ts,
        "is_complete": r.is_complete,
        "planned_questions": acc.get("planned_questions"),
        "succeeded_questions": acc.get("succeeded_questions"),
        "overall_mean_score_percent": acc.get("overall_mean_score_percent"),
        "llm_total_tokens": as_dict(s4.get("all_llm")).get("total_tokens"),
        "total_wall_seconds": s1.get("total_wall_seconds"),
        "archive_reason": reason,
        "report_json": r.report_json,
        "report_md": r.report_md,
        "report_html": r.report_html,
    }


def partition_latest_runs(
    runs: Sequence[LoadedSubjectReport], *, include_all_runs: bool = False
) -> tuple[list[LoadedSubjectReport], list[dict[str, Any]]]:
    """Keep the latest complete run per (subject_id, config_group) and archive older ones."""
    if include_all_runs or len(runs) <= 1:
        return list(runs), []
    buckets: dict[tuple[str, str], list[LoadedSubjectReport]] = defaultdict(list)
    for r in runs:
        buckets[(r.subject_id, r.config_group)].append(r)
    winners: list[LoadedSubjectReport] = []
    archived: list[tuple[LoadedSubjectReport, str]] = []
    for items in buckets.values():
        if len(items) == 1:
            winners.append(items[0])
            continue
        ordered = sorted(items, key=lambda r: (1 if r.is_complete else 0, r.sort_ts, r.run_dir_rel))
        winners.append(ordered[-1])
        for older in reversed(ordered[:-1]):
            reason = "已被当日更新运行替代" if older.is_complete else "未完成/部分失败"
            archived.append((older, reason))
    base_counts = Counter((r.subject_name, r.config_group) for r in winners)
    used: set[str] = set()
    normalized: list[LoadedSubjectReport] = []
    for r in winners:
        base_lbl = f"{r.subject_name} ({r.config_group})"
        label = (
            base_lbl
            if (base_counts[(r.subject_name, r.config_group)] == 1 and base_lbl not in used)
            else r.label
        )
        if label in used:
            num = 2
            while f"{label} #{num}" in used:
                num += 1
            label = f"{label} #{num}"
        used.add(label)
        normalized.append(replace(r, label=label))
    normalized.sort(key=run_sort_key)
    archived_sorted = sorted(
        archived, key=lambda pair: (pair[0].sort_ts, pair[0].run_dir_rel), reverse=True
    )
    historical_rows = [_historical_row(r, reason) for r, reason in archived_sorted]
    return normalized, historical_rows
