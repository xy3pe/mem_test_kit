"""Project report metrics into a compact workbench target summary."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any

from pydantic import TypeAdapter, ValidationError
from typing_extensions import TypedDict

from mem_eval.common.repo_url import short_repo_label
from mem_eval_workbench.reporting.migrations import (
    effective_mean_score_percent,
    is_report_official_main,
    is_smoke_run,
)
from mem_eval_workbench.reporting.report_io import safe_read_json

_CUTOFF_RE = re.compile(r"_top(\d+)$", re.IGNORECASE)
_SUBJECT_DISPLAY_NAMES: dict[str, str] = {
    "agent_memory": "Agent Memory",
    "resurface": "Resurface",
    "mnemotree": "mnemotree",
}


def parse_target_dir_identity(raw_id: str) -> tuple[str, str, str, int | None]:
    """Derive ``(subject_id, subject_name, config_group, cutoff)`` from a target dir or ID."""
    text = str(raw_id or "").strip()
    if "__" in text:
        subject_id, config_group = text.split("__", 1)
    elif text in _SUBJECT_DISPLAY_NAMES:
        subject_id, config_group = text, ""
    else:
        subject_id, config_group = "", ""
    if subject_id in {"resurface", "mnemotree"} and config_group.startswith("default_"):
        config_group = f"{subject_id}_{config_group}"
    subject_name = _SUBJECT_DISPLAY_NAMES.get(subject_id, subject_id or text)
    cutoff_match = _CUTOFF_RE.search(config_group or text)
    cutoff = int(cutoff_match.group(1)) if cutoff_match else None
    return subject_id, subject_name, config_group, cutoff


def normalize_cache_section(sec6: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize report section 6 cache stats into UI-expected ``{llm, embedding}`` shape."""
    if not isinstance(sec6, Mapping) or not sec6:
        return {}
    out: dict[str, Any] = {}
    llm_c = sec6["llm_cache"] if isinstance(sec6.get("llm_cache"), Mapping) else {}
    if llm_c.get("hit_rate_percent") is not None:
        out["llm"] = {
            "hits": int(llm_c.get("hits") or 0),
            "total": int(llm_c.get("lookups") or llm_c.get("total") or 0),
            "hit_rate_percent": float(llm_c["hit_rate_percent"]),
        }
    emb_c = sec6["embedding_cache"] if isinstance(sec6.get("embedding_cache"), Mapping) else {}
    rate = (
        emb_c.get("item_hit_rate_percent")
        if emb_c.get("item_hit_rate_percent") is not None
        else emb_c.get("hit_rate_percent")
    )
    if rate is not None:
        out["embedding"] = {
            "hits": int(emb_c.get("item_hits") or emb_c.get("hits") or 0),
            "total": int(emb_c.get("item_lookups") or emb_c.get("lookups") or 0),
            "hit_rate_percent": float(rate),
        }
    return out


def extract_report_fields(
    report: Mapping[str, Any] | None,
    spec_doc: Mapping[str, Any],
    tdir_name: str,
) -> dict[str, Any]:
    s1 = (report.get("1_test_subject") or {}) if isinstance(report, Mapping) else {}
    s2 = (report.get("2_config_group") or {}) if isinstance(report, Mapping) else {}
    s3 = (
        (report.get("3_question_results_and_accuracy") or {}) if isinstance(report, Mapping) else {}
    )
    s5 = (report.get("5_question_duration_by_stage") or {}) if isinstance(report, Mapping) else {}
    acc = (
        s3["overall_accuracy"]
        if isinstance(s3, Mapping) and isinstance(s3.get("overall_accuracy"), Mapping)
        else {}
    )
    lp = (
        s5["latency_profile"]
        if isinstance(s5, Mapping) and isinstance(s5.get("latency_profile"), Mapping)
        else {}
    )
    sel = (
        s1["selection"]
        if isinstance(s1, Mapping) and isinstance(s1.get("selection"), Mapping)
        else {}
    )
    spec_subj = spec_doc["subject"] if isinstance(spec_doc.get("subject"), Mapping) else {}
    spec_cg = spec_doc["config_group"] if isinstance(spec_doc.get("config_group"), Mapping) else {}
    prof_meta = (
        s2["profile_metadata"]
        if isinstance(s2.get("profile_metadata"), Mapping)
        else (
            spec_cg["profile_metadata"]
            if isinstance(spec_cg.get("profile_metadata"), Mapping)
            else {}
        )
    )
    fb_sid, fb_sname, fb_group, fb_cutoff = parse_target_dir_identity(tdir_name)
    subject_id = str(s1.get("subject_id") or spec_subj.get("subject_id") or fb_sid)
    subject_name = str(
        s1.get("subject_name")
        or spec_subj.get("subject_name")
        or _SUBJECT_DISPLAY_NAMES.get(subject_id, fb_sname or tdir_name)
    )
    config_group = str(s2.get("config_group") or spec_cg.get("name") or fb_group)
    repo_url = str(
        s1.get("sut_repo") or s1.get("repository") or spec_subj.get("repository") or ""
    ).strip()
    sut_ref = str(s1.get("ref") or s1.get("sut_branch") or spec_subj.get("ref") or "").strip()
    sut_mr = str(s1.get("sut_mr") or spec_subj.get("sut_mr") or "").strip()
    commit = str(s1.get("commit") or spec_subj.get("commit") or "")[:12]
    selection_key = str((sel or {}).get("selection_key") or "")
    planned = acc.get("planned_questions") if isinstance(acc, Mapping) else None
    succeeded = acc.get("succeeded_questions") if isinstance(acc, Mapping) else None
    score = effective_mean_score_percent(acc) if isinstance(acc, Mapping) else None
    sec6 = (
        (report.get("6_cache_hit_rate_stats") or report.get("6_cache_and_transport_summary"))
        if isinstance(report, Mapping)
        else None
    )
    official = bool(is_report_official_main(s1)) if s1 else True
    smoke = bool(
        is_smoke_run(
            selection_key=selection_key,
            run_dir_name=tdir_name,
            planned_questions=planned,
        )
    )
    return {
        "target_id": str(spec_doc.get("target_id") or tdir_name),
        "subject_id": subject_id,
        "subject_name": subject_name,
        "config_group": config_group,
        "repository": repo_url,
        "repo_label": short_repo_label(repo_url) if repo_url else "",
        "sut_ref": sut_ref,
        "sut_mr": sut_mr,
        "commit": commit,
        "selection_key": selection_key,
        "cutoff": (
            s2.get("primary_cutoff")
            or s3.get("primary_cutoff")
            or spec_cg.get("primary_cutoff")
            or fb_cutoff
        ),
        "score": score,
        "planned": planned,
        "succeeded": succeeded,
        "ret_p50_ms": ((lp.get("retrieval") or {}).get("net_ms") or {}).get("p50"),
        "ret_p95_ms": ((lp.get("retrieval") or {}).get("net_ms") or {}).get("p95"),
        "write_p50_ms": ((lp.get("write") or {}).get("add_ack_ms") or {}).get("p50"),
        "e2e_p50_s": ((lp.get("user_e2e") or {}).get("net_seconds") or {}).get("p50"),
        "cache": normalize_cache_section(sec6),
        "is_official_main": official,
        "is_smoke": smoke,
        "is_formal_daily": bool(official and not smoke),
        "profile_id": str((prof_meta or {}).get("system_profile_id") or ""),
        "report_started_at": str(s1.get("started_at") or s1.get("generated_at") or ""),
        "report_finished_at": str(s1.get("finished_at") or s1.get("generated_at") or ""),
    }


class _Accuracy(TypedDict, total=False):
    primary_cutoff: Any
    overall_accuracy: Any
    failure_diagnosis_summary: Any


class _Usage(TypedDict, total=False):
    accounting_note: Any
    totals_by_stage: Any


class _Duration(TypedDict, total=False):
    accounting_note: Any
    summary: Any
    latency_profile: Any


# Skip the three large question arrays during JSON parsing, before creating Python objects.
_ReportSummary = TypedDict(
    "_ReportSummary",
    {
        "schema_version": Any,
        "1_test_subject": Any,
        "2_config_group": Any,
        "3_question_results_and_accuracy": _Accuracy,
        "4_question_token_usage_by_stage": _Usage,
        "5_question_duration_by_stage": _Duration,
        "6_cache_hit_rate_stats": Any,
        "6_cache_and_transport_summary": Any,
    },
    total=False,
)
_SUMMARY = TypeAdapter(_ReportSummary)
_REPORT_LOCKS = tuple(Lock() for _ in range(32))


def _read_summary(path: Path, size: int) -> Any:
    if size > 128 * 1024:
        try:
            return _SUMMARY.validate_json(path.read_bytes())
        except OSError:
            return None
        except ValidationError:
            # Older reports can use null or non-object sections.
            return safe_read_json(path)
    return safe_read_json(path)


def report_version(path: Path) -> tuple[int, int, int]:
    """Return ``(ino, mtime_ns, size)`` cache key for a report, or zeroes when unavailable."""
    try:
        st = path.stat()
        return st.st_ino, st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0, 0


def catalog_response(
    root: Path,
    days: list[dict[str, Any]],
    versions: dict[str, tuple[Any, ...]] | None,
    *,
    available: bool,
) -> dict[str, Any]:
    """Optionally fingerprint the reports selected for this period's chart."""
    catalog: dict[str, Any] = {
        "available": available,
        "reports_dir": str(root),
        "has_trend": bool(days),
        "days": days,
    }
    if versions is not None:
        # Reuse the summary cache keys plus rendered link flags for chart freshness.
        digest = hashlib.sha256()
        for day in days:
            has_summary = int(bool(day.get("has_summary")))
            for row in day["runs"]:
                name = row["run_dir"]
                has_html = int(bool(row.get("has_html")))
                digest.update(f"{name}:{versions[name]}:{has_html}:{has_summary}\n".encode())
        catalog["trend_revision"] = digest.hexdigest()[:24]
    return catalog


@lru_cache(maxsize=1024)
def _parse_suite_meta(path_str: str, inode: int, mtime_ns: int, size: int) -> dict[str, Any]:
    del inode, mtime_ns, size
    try:
        loaded = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def load_suite_meta(day_dir: Path) -> dict[str, Any]:
    """Read ``.console-suite/suite.json`` cached by file stat so edits invalidate immediately."""
    suite_meta_path = day_dir / ".console-suite" / "suite.json"
    try:
        st = suite_meta_path.stat()
    except OSError:
        return {}
    cached = _parse_suite_meta(str(suite_meta_path), st.st_ino, st.st_mtime_ns, st.st_size)
    return deepcopy(cached) if cached else {}


@lru_cache(maxsize=2048)
def _parse_profile_suite_batch_id(path_str: str, inode: int, mtime_ns: int, size: int) -> str:
    del inode, mtime_ns, size
    try:
        doc = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(doc, dict):
        return ""
    if str(doc.get("trigger_source") or "").strip() != "profile_suite":
        return ""
    return str(doc.get("daily_batch_id") or "").strip()


def profile_suite_batch_ids(task_root: Path | None) -> set[str]:
    """Return daily batch IDs belonging to profile_suite tasks, cached per task.json stat."""
    if task_root is None:
        return set()
    try:
        with os.scandir(task_root) as scan_iter:
            entries = list(scan_iter)
    except OSError:
        return set()
    out: set[str] = set()
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        tfile = os.path.join(entry.path, "task.json")
        try:
            st = os.stat(tfile)
        except OSError:
            continue
        bid = _parse_profile_suite_batch_id(tfile, st.st_ino, st.st_mtime_ns, st.st_size)
        if bid:
            out.add(bid)
    return out


def read_daily_report_summary(path: Path) -> dict[str, Any] | None:
    """Return shared read-only metadata, invalidated even on same-size atomic replacement."""
    try:
        stat = path.stat()
    except OSError:
        return None
    # The chart and archive may miss the same cache entry concurrently.
    with _REPORT_LOCKS[stat.st_ino % len(_REPORT_LOCKS)]:
        return _compact_report(path.absolute(), stat.st_ino, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=512)
def _compact_report(path: Path, inode: int, mtime_ns: int, size: int) -> dict[str, Any] | None:
    del inode, mtime_ns
    report = _read_summary(path, size)
    if not isinstance(report, dict):
        return None
    summary = {"schema_version": report.get("schema_version")}
    for key in (
        "1_test_subject",
        "2_config_group",
        "3_question_results_and_accuracy",
        "4_question_token_usage_by_stage",
        "5_question_duration_by_stage",
        "6_cache_hit_rate_stats",
        "6_cache_and_transport_summary",
    ):
        section = report.get(key)
        if isinstance(section, dict):
            section.pop("questions", None)
            summary[key] = section
        else:
            summary[key] = {}
    return summary


def task_report_summary(folder: Path) -> tuple[Any, int, int] | None:
    """Only an existing report with coherent question counts can establish success."""
    report = read_daily_report_summary(folder / "run" / "daily_eval_report.json")
    section = report.get("3_question_results_and_accuracy") if isinstance(report, dict) else None
    acc = section.get("overall_accuracy") if isinstance(section, dict) else None
    if not isinstance(acc, dict):
        return None
    planned, completed = acc.get("planned_questions"), acc.get("succeeded_questions")
    if not isinstance(planned, int) or not isinstance(completed, int):
        return None
    if isinstance(planned, bool) or isinstance(completed, bool):
        return None
    if planned <= 0 or not 0 <= completed <= planned:
        return None
    return effective_mean_score_percent(acc), planned, completed
