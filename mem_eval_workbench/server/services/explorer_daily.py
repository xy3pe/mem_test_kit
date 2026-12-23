"""Discovery and resolution of daily/weekly report directories for Memory Explorer."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mem_eval_workbench.daily.retention_backend import parse_date_dir
from mem_eval_workbench.daily.routine_origin import batch_origin
from mem_eval_workbench.server.services import daily_live, report_projection

_BATCH_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$")
_BATCH_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
_COMPETITOR_PREFIXES = ("resurface", "mnemotree", "starwing")


def daily_explorer_id(batch_id: str, run_name: str) -> str:
    """Return a deterministic 32-hex Explorer ID for ``<batch_id>/<run_name>``."""
    return hashlib.sha256(f"daily-report:{batch_id}/{run_name}".encode()).hexdigest()[:32]


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _batch_iso_time(batch_id: str, suite_meta: Mapping[str, Any]) -> str:
    started = str(suite_meta.get("started_at") or "").strip()
    if started:
        return started
    match = _BATCH_TS_RE.match(batch_id)
    if match:
        return f"{match.group(1)}T{match.group(2)}:{match.group(3)}:{match.group(4)}+08:00"
    if _BATCH_DATE_RE.match(batch_id):
        return f"{batch_id}T00:00:00+08:00"
    return ""


def _suite_index_by_dir(batch_dir: Path) -> dict[str, dict[str, Any]]:
    doc = _read_json_dict(batch_dir / "daily-suite-index.json")
    raw = doc.get("reports")
    if not isinstance(raw, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = str(item.get("output_dir") or item.get("target_id") or "").strip()
        if key:
            out[key] = item
    return out


def _read_report_fields(run_dir: Path) -> dict[str, Any] | None:
    report_path = run_dir / "daily_eval_report.json"
    summary = report_projection.read_daily_report_summary(report_path)
    if summary is None:
        return None
    spec_doc = _read_json_dict(run_dir / "run-spec.json")
    return report_projection.extract_report_fields(summary, spec_doc, run_dir.name)


def _is_agent_memory_run(run_dir: Path, idx_entry: Mapping[str, Any]) -> bool:
    subj = str(idx_entry.get("subject_id") or "").strip()
    if subj:
        return subj == "agent_memory"
    if run_dir.name.startswith("agent_memory"):
        return True
    if any(run_dir.name.startswith(prefix) for prefix in _COMPETITOR_PREFIXES):
        return False
    fields = _read_report_fields(run_dir)
    return bool(fields and fields.get("subject_id") == "agent_memory")


def _has_explorer_data(run_dir: Path) -> bool:
    if (run_dir / "artifacts" / "canonical" / "history-builds").is_dir():
        return True
    if (run_dir / "daily_eval_report.json").is_file():
        return True
    return (run_dir / "runtime" / "run_store.sqlite3").is_file()


def _config_group_from_name(run_name: str) -> str:
    if "__" in run_name:
        return run_name.split("__", 1)[1]
    return run_name


def _infer_run_status(
    run_dir: Path,
    idx_entry: Mapping[str, Any],
    *,
    has_report: bool,
    active_batch: bool,
) -> tuple[str, Any]:
    raw_status = str(idx_entry.get("status") or "").strip()
    if raw_status:
        return raw_status, idx_entry.get("succeeded_questions")
    if active_batch and not has_report:
        q_prog = daily_live.read_job_progress(run_dir).get("query_eval") or {}
        completed = int(q_prog.get("succeeded") or 0) if q_prog else None
        return "running", completed
    if has_report:
        return "succeeded", None
    run_status = _read_json_dict(run_dir / "run-status.json")
    status_val = str(
        run_status.get("state")
        or run_status.get("completion_reason")
        or run_status.get("status")
        or ""
    ).strip()
    return (status_val or "failed"), None


def _resolve_commit_and_ref(
    suite_meta: Mapping[str, Any], fields: Mapping[str, Any] | None
) -> tuple[str, str]:
    raw_sut = suite_meta.get("sut_source")
    sut_src: Mapping[str, Any] = raw_sut if isinstance(raw_sut, Mapping) else {}
    raw_resolved = suite_meta.get("resolved_code")
    resolved: Mapping[str, Any] = raw_resolved if isinstance(raw_resolved, Mapping) else {}
    raw_agent = resolved.get("agent_memory")
    agent_code: Mapping[str, Any] = raw_agent if isinstance(raw_agent, Mapping) else {}
    commit = str(
        agent_code.get("short_commit")
        or agent_code.get("commit")
        or sut_src.get("short_commit")
        or sut_src.get("commit")
        or (fields.get("commit") if fields else "")
        or ""
    )[:12]
    sut_ref = str(
        agent_code.get("ref") or sut_src.get("ref") or suite_meta.get("sut_ref") or ""
    ).strip()
    return commit, sut_ref


def _build_daily_catalog_row(
    batch_dir: Path,
    run_dir: Path,
    suite_meta: Mapping[str, Any],
    idx_entry: Mapping[str, Any],
    *,
    active_batch: bool,
) -> dict[str, Any]:
    batch_id = batch_dir.name
    run_name = run_dir.name
    has_report = (run_dir / "daily_eval_report.json").is_file()
    fields = None if idx_entry else (_read_report_fields(run_dir) if has_report else None)
    config_group = str(
        idx_entry.get("config_group")
        or (fields.get("config_group") if fields else "")
        or _config_group_from_name(run_name)
    )
    subject_name = str(
        idx_entry.get("subject_name")
        or (fields.get("subject_name") if fields else "")
        or "Agent Memory"
    )
    status, completed = _infer_run_status(
        run_dir, idx_entry, has_report=has_report, active_batch=active_batch
    )
    if completed is None and fields is not None:
        completed = fields.get("succeeded")
    planned = idx_entry.get("planned_questions")
    if planned is None and fields is not None:
        planned = fields.get("planned")
    if planned is None:
        planned = suite_meta.get("question_count")
    score = idx_entry.get("overall_mean_score_percent")
    if score is None and fields is not None:
        score = fields.get("score")
    cutoff = idx_entry.get("primary_cutoff")
    if cutoff is None and fields is not None:
        cutoff = fields.get("cutoff")
    if cutoff is None:
        spec_cg = _read_json_dict(run_dir / "run-spec.json").get("config_group")
        cutoff = spec_cg.get("primary_cutoff") if isinstance(spec_cg, Mapping) else None
    if cutoff is None:
        cutoff = report_projection.parse_target_dir_identity(run_name)[3]
    commit, sut_ref = _resolve_commit_and_ref(suite_meta, fields)
    plan, trigger = batch_origin(suite_meta if isinstance(suite_meta, dict) else None)
    created = _batch_iso_time(batch_id, suite_meta)
    return {
        "id": daily_explorer_id(batch_id, run_name),
        "name": f"{subject_name} · {config_group}",
        "created": created,
        "started": created,
        "status": status,
        "daily_batch_id": batch_id,
        "trigger_source": str(suite_meta.get("trigger_source") or "routine"),
        "routine_plan": plan,
        "trigger": trigger,
        "daily_is_sweep": bool(suite_meta.get("is_sweep", False)),
        "cutoff": cutoff,
        "planned": planned,
        "completed": completed,
        "commit": commit,
        "sut_ref": sut_ref,
        "backend_mode": "ephemeral-docker",
        "ephemeral_backend_destroyed": status != "running",
        "has_report": has_report,
        "report_url": (
            f"/daily-reports/{quote(batch_id, safe='')}/{quote(run_name, safe='')}"
            "/daily_eval_report.html"
            if has_report
            else ""
        ),
        "score": score,
    }


def _iter_daily_agent_runs(
    daily_reports: Path | None,
) -> list[tuple[Path, Path, dict[str, Any], dict[str, Any], bool]]:
    if daily_reports is None:
        return []
    root = Path(daily_reports).resolve()
    if not root.is_dir():
        return []
    status_doc = daily_live.get_daily_run_status(root)
    active_batch_id = str(status_doc.get("batch_id") or "") if status_doc.get("active") else ""
    found: list[tuple[Path, Path, dict[str, Any], dict[str, Any], bool]] = []
    for batch_dir in sorted(root.iterdir(), reverse=True):
        if not batch_dir.is_dir() or parse_date_dir(batch_dir.name) is None:
            continue
        suite_meta = report_projection.load_suite_meta(batch_dir)
        idx_map = _suite_index_by_dir(batch_dir)
        is_active = batch_dir.name == active_batch_id
        for child in sorted(batch_dir.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            idx_entry = idx_map.get(child.name, {})
            if not _is_agent_memory_run(child, idx_entry):
                continue
            if not _has_explorer_data(child):
                continue
            found.append((batch_dir, child, suite_meta, idx_entry, is_active))
    return found


def daily_catalog_rows(
    daily_reports: Path | None,
    *,
    existing_keys: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Return Explorer catalog rows for daily/weekly runs not mirrored in ``console-tasks``."""
    rows: list[dict[str, Any]] = []
    for batch_dir, child, suite_meta, idx_entry, is_active in _iter_daily_agent_runs(daily_reports):
        if (batch_dir.name, child.name) in existing_keys:
            continue
        rows.append(
            _build_daily_catalog_row(
                batch_dir, child, suite_meta, idx_entry, active_batch=is_active
            )
        )
    return rows


def resolve_daily_folder(daily_reports: Path | None, task_id: str) -> Path | None:
    """Resolve a deterministic 32-hex Explorer ID back to its daily/weekly target directory."""
    if daily_reports is None:
        return None
    root = Path(daily_reports).resolve()
    if not root.is_dir():
        return None
    for batch_dir in sorted(root.iterdir(), reverse=True):
        if not batch_dir.is_dir() or parse_date_dir(batch_dir.name) is None:
            continue
        for child in sorted(batch_dir.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            if daily_explorer_id(batch_dir.name, child.name) == task_id:
                resolved = child.resolve()
                if resolved.is_relative_to(root) and _has_explorer_data(resolved):
                    return resolved
    return None


def _is_safe_segment(value: str) -> bool:
    return bool(value) and "/" not in value and "\\" not in value


def resolve_daily_report_id(daily_reports: Path | None, *, date: str, run_name: str) -> str | None:
    """Resolve ``<date>/<run_name>`` under ``daily_reports`` to its deterministic Explorer ID."""
    if daily_reports is None or not _is_safe_segment(date) or not _is_safe_segment(run_name):
        return None
    if parse_date_dir(date) is None or run_name.startswith((".", "_")):
        return None
    root = Path(daily_reports).resolve()
    target = (root / date / run_name).resolve()
    if not target.is_relative_to(root) or not target.is_dir():
        return None
    if not _has_explorer_data(target):
        return None
    idx_entry = _suite_index_by_dir(target.parent).get(run_name, {})
    if not _is_agent_memory_run(target, idx_entry):
        return None
    return daily_explorer_id(date, run_name)


__all__ = [
    "daily_catalog_rows",
    "daily_explorer_id",
    "resolve_daily_folder",
    "resolve_daily_report_id",
]
