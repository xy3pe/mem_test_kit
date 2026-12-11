"""Centralized read-only schema compatibility and legacy report normalizers.

All archived report format quirks (missing ``schema_version``, legacy ``cutoff``
field instead of ``top_k``, missing ``active_subject_runs``, legacy fork/smoke
detection) are normalized here so downstream builders and renderers consume one
canonical representation.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

DAILY_REPORT_SCHEMA_VERSION = 1
DAILY_SUMMARY_SCHEMA_VERSION = 1
DAILY_DIFF_SCHEMA_VERSION = 1
DAILY_TREND_SCHEMA_VERSION = 1

OFFICIAL_SUT_REPO_SLUG = "openjiuwen/agent-memory"
OFFICIAL_SUT_BRANCH = "mem2.0"
DEFAULT_ALLOWED_GIT_HOSTS = frozenset({"gitcode.com", "github.com"})

_REQUIRED_REPORT_SECTIONS = (
    "1_test_subject",
    "2_config_group",
    "3_question_results_and_accuracy",
    "4_question_token_usage_by_stage",
    "5_question_duration_by_stage",
    "6_cache_hit_rate_stats",
)
_SMOKE_TOKENS = ("smoke", "mini", "console-one", "one-", "targeted", "custom")


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _parse_int_opt(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _allowed_git_hosts() -> frozenset[str]:
    extra = os.getenv("MINI8_ALLOWED_SUT_HOSTS", "").strip()
    if not extra:
        return DEFAULT_ALLOWED_GIT_HOSTS
    hosts = set(DEFAULT_ALLOWED_GIT_HOSTS)
    for item in extra.split(","):
        host = item.strip().lower()
        if host and re.fullmatch(r"[a-z0-9.-]+", host):
            hosts.add(host)
    return frozenset(hosts)


def _is_official_repo_url(raw_url: str) -> bool:
    text = raw_url.strip()
    if not text:
        return True
    parsed = urlsplit(text)
    host = (parsed.hostname or "").strip().lower()
    if host != "gitcode.com":
        return False
    path = parsed.path.strip("/").removesuffix(".git").lower()
    return path == OFFICIAL_SUT_REPO_SLUG


def is_report_official_main(subject_section: Mapping[str, Any]) -> bool:
    """Return True when a report's ``1_test_subject`` represents official mem2.0 main."""
    if not isinstance(subject_section, Mapping):
        return True
    if "is_official_main" in subject_section and isinstance(
        subject_section["is_official_main"], bool
    ):
        return bool(subject_section["is_official_main"])
    if subject_section.get("is_custom_branch") or str(subject_section.get("sut_mr") or "").strip():
        return False
    ref = str(subject_section.get("ref") or subject_section.get("sut_branch") or "").strip()
    if ref and ref != OFFICIAL_SUT_BRANCH:
        return False
    explicit_repo = str(subject_section.get("sut_repo") or "").strip()
    if explicit_repo and not _is_official_repo_url(explicit_repo):
        return False
    subj_type = str(subject_section.get("subject_type") or "").strip()
    subj_id = str(subject_section.get("subject_id") or "").strip()
    if subj_type == "agent_memory" or subj_id == "agent_memory":
        repo = str(subject_section.get("repository") or "").strip()
        if repo:
            host = (urlsplit(repo).hostname or "").strip().lower()
            if host in _allowed_git_hosts() and not _is_official_repo_url(repo):
                return False
    return True


def is_smoke_run(
    *,
    selection_key: str,
    run_dir_name: str,
    planned_questions: Any,
    subject_section: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a run belongs to a smoke/mini/targeted subset rather than formal daily."""
    if isinstance(subject_section, Mapping) and bool(subject_section.get("is_smoke")):
        return True
    low_run = run_dir_name.strip().lower()
    if low_run.endswith(("__smoke", "-smoke", "__mini8", "-mini8")):
        return True
    low_sel = selection_key.strip().lower()
    if any(tok in low_sel for tok in _SMOKE_TOKENS):
        return True
    is_small_int = (
        isinstance(planned_questions, int)
        and not isinstance(planned_questions, bool)
        and 0 < planned_questions <= 16
    )
    return is_small_int and low_sel not in ("", "unknown") and not low_sel.startswith("daily")


def _normalize_question_row(row: Mapping[str, Any], primary_cutoff: int) -> dict[str, Any]:
    out = dict(row)
    top_k = _parse_int_opt(out.get("top_k"))
    if top_k is None:
        top_k = _parse_int_opt(out.get("cutoff"))
    if top_k is not None:
        out["top_k"] = top_k
    if "is_primary_cutoff" not in out and top_k is not None:
        out["is_primary_cutoff"] = top_k == primary_cutoff
    return out


def _normalize_token_row(row: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(row)
    top_k = _parse_int_opt(out.get("top_k"))
    if top_k is None:
        top_k = _parse_int_opt(out.get("cutoff"))
    if top_k is not None:
        out["top_k"] = top_k
    return out


def _normalize_duration_row(row: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(row)
    top_k = _parse_int_opt(out.get("top_k"))
    if top_k is None:
        top_k = _parse_int_opt(out.get("cutoff"))
    if top_k is not None:
        out["top_k"] = top_k
    if not isinstance(out.get("stages_seconds"), Mapping):
        out["stages_seconds"] = {}
    return out


def normalize_daily_report(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a daily report dict (including archived legacy schemas) without mutating input."""
    if not isinstance(doc, Mapping):
        raise ValueError("report root must be a JSON object")
    out = dict(doc)
    raw_version = _parse_int_opt(out.get("schema_version"))
    out["schema_version"] = raw_version if raw_version is not None else DAILY_REPORT_SCHEMA_VERSION
    out.setdefault("report_kind", "daily_subject_evaluation_report")

    s1 = _as_dict(out.get("1_test_subject"))
    s2 = _as_dict(out.get("2_config_group"))
    s3 = _as_dict(out.get("3_question_results_and_accuracy"))
    s4 = _as_dict(out.get("4_question_token_usage_by_stage"))
    s5 = _as_dict(out.get("5_question_duration_by_stage"))
    s6 = _as_dict(out.get("6_cache_hit_rate_stats"))

    pc = _parse_int_opt(s3.get("primary_cutoff")) or _parse_int_opt(s2.get("primary_cutoff")) or 50
    s3["primary_cutoff"] = pc
    s2.setdefault("primary_cutoff", pc)
    if not isinstance(s2.get("cutoffs"), list):
        s2["cutoffs"] = [pc]

    if isinstance(s3.get("questions"), list):
        s3["questions"] = [
            _normalize_question_row(q, pc) for q in s3["questions"] if isinstance(q, Mapping)
        ]

    if isinstance(s4.get("questions"), list):
        s4["questions"] = [
            _normalize_token_row(r) for r in s4["questions"] if isinstance(r, Mapping)
        ]

    if isinstance(s5.get("questions"), list):
        s5["questions"] = [
            _normalize_duration_row(r) for r in s5["questions"] if isinstance(r, Mapping)
        ]
    if not isinstance(s5.get("summary"), Mapping):
        s5["summary"] = {"by_stage_seconds": {}}
    else:
        summary_s5 = dict(s5["summary"])
        if not isinstance(summary_s5.get("by_stage_seconds"), Mapping):
            summary_s5["by_stage_seconds"] = {}
        s5["summary"] = summary_s5

    out["1_test_subject"] = s1
    out["2_config_group"] = s2
    out["3_question_results_and_accuracy"] = s3
    out["4_question_token_usage_by_stage"] = s4
    out["5_question_duration_by_stage"] = s5
    out["6_cache_hit_rate_stats"] = s6
    return out


def validate_daily_report_sections(
    doc: Mapping[str, Any], *, require_s5: bool = True, source: Any = None
) -> None:
    """Validate that required sections exist as JSON objects."""
    prefix = f"{source}: " if source is not None else ""
    if not isinstance(doc, Mapping):
        raise ValueError(f"{prefix}report root must be a JSON object")
    required = (
        _REQUIRED_REPORT_SECTIONS
        if require_s5
        else tuple(s for s in _REQUIRED_REPORT_SECTIONS if s != "5_question_duration_by_stage")
    )
    for section_key in required:
        if not isinstance(doc.get(section_key), Mapping):
            raise ValueError(f"{prefix}missing or invalid section {section_key}")


def normalize_daily_summary(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a daily summary payload (including legacy JSON missing newer count fields)."""
    out = dict(doc)
    raw_version = _parse_int_opt(out.get("schema_version"))
    out["schema_version"] = raw_version if raw_version is not None else DAILY_SUMMARY_SCHEMA_VERSION
    total = int(out.get("total_subject_runs") or 0)
    if "active_subject_runs" not in out or out["active_subject_runs"] is None:
        out["active_subject_runs"] = total
    if "archived_subject_runs" not in out or out["archived_subject_runs"] is None:
        out["archived_subject_runs"] = max(0, total - int(out["active_subject_runs"]))
    out.setdefault("skipped_runs", [])
    out.setdefault("selection_groups", [])
    return out


def normalize_daily_trend(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a cross-day trend payload so older archived JSON renders cleanly."""
    out = dict(doc)
    raw_version = _parse_int_opt(out.get("schema_version"))
    out["schema_version"] = raw_version if raw_version is not None else DAILY_TREND_SCHEMA_VERSION
    rows = list(out.get("rows") or ())
    primary_rows = list(out.get("primary_rows") or ())
    archived_rows = list(out.get("archived_rows") or ())
    if not primary_rows and not archived_rows and rows:
        primary_rows = [
            r for r in rows if isinstance(r, Mapping) and r.get("is_primary_daily_run", True)
        ]
        archived_rows = [
            r for r in rows if isinstance(r, Mapping) and not r.get("is_primary_daily_run", True)
        ]
    out["rows"] = rows
    out["primary_rows"] = primary_rows
    out["archived_rows"] = archived_rows
    out.setdefault("date_count", len({r.get("run_date") for r in rows if isinstance(r, Mapping)}))
    out.setdefault("report_count", len(rows))
    out.setdefault("primary_report_count", len(primary_rows))
    out.setdefault("archived_report_count", len(archived_rows))
    return out


__all__ = [
    "DAILY_DIFF_SCHEMA_VERSION",
    "DAILY_REPORT_SCHEMA_VERSION",
    "DAILY_SUMMARY_SCHEMA_VERSION",
    "DAILY_TREND_SCHEMA_VERSION",
    "OFFICIAL_SUT_BRANCH",
    "OFFICIAL_SUT_REPO_SLUG",
    "is_report_official_main",
    "is_smoke_run",
    "normalize_daily_report",
    "normalize_daily_summary",
    "normalize_daily_trend",
    "validate_daily_report_sections",
]
