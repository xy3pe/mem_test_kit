"""Live daily suite execution progress, job status, and log tail inspection."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mem_eval_workbench.server.services import task_store

STATE_FILENAME = ".daily-trigger-state.json"
LOCK_FILENAME = ".daily-trigger.lock"


def _read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_job_progress(run_dir: Path) -> dict[str, dict[str, int]]:
    """Inspect SQLite ``evaluation_jobs`` progress counters for a running target dir."""
    db_path = Path(run_dir) / "run-store.sqlite3"
    if not db_path.is_file():
        return {}
    counts: dict[str, dict[str, int]] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        try:
            cur = conn.execute(
                "SELECT job_kind, status, COUNT(*) FROM evaluation_jobs GROUP BY job_kind, status"
            )
            for kind, status, cnt in cur.fetchall():
                bucket = counts.setdefault(str(kind), {})
                bucket[str(status)] = int(cnt)
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return counts


def read_cache_summary(run_dir: Path) -> dict[str, Any]:
    """Read cache summary from a finished report if present."""
    report = _read_json_safe(Path(run_dir) / "daily_eval_report.json")
    if isinstance(report, Mapping):
        sec6 = report.get("6_cache_and_transport_summary")
        if isinstance(sec6, Mapping):
            return dict(sec6)
    return {}


def inspect_target_dir(target_dir: Path, *, suite_active: bool = False) -> dict[str, Any]:
    """Summarize one target subdirectory inside a daily batch directory."""
    tdir = Path(target_dir)
    report_path = tdir / "daily_eval_report.json"
    report = _read_json_safe(report_path)
    progress = read_job_progress(tdir)
    has_report = isinstance(report, Mapping)
    score: float | None = None
    planned: int | None = None
    succeeded: int | None = None
    subject_id = ""
    subject_name = tdir.name
    config_group = ""
    if has_report:
        s1 = report.get("1_test_subject") or {}
        s2 = report.get("2_config_group") or {}
        s3 = report.get("3_question_results_and_accuracy") or {}
        acc = s3.get("overall_accuracy") if isinstance(s3, Mapping) else {}
        subject_id = str(s1.get("subject_id") or "")
        subject_name = str(s1.get("subject_name") or tdir.name)
        config_group = str(s2.get("config_group") or "")
        if isinstance(acc, Mapping):
            score = acc.get("overall_mean_score_percent")
            planned = acc.get("planned_questions")
            succeeded = acc.get("succeeded_questions")
    status = "succeeded" if has_report else ("running" if suite_active else "incomplete")
    return {
        "id": tdir.name,
        "name": subject_name,
        "subject_id": subject_id,
        "config_group": config_group,
        "status": status,
        "has_report": has_report,
        "has_html": (tdir / "daily_eval_report.html").is_file(),
        "score": score,
        "planned": planned,
        "succeeded": succeeded,
        "progress": progress,
        "cache_summary": read_cache_summary(tdir),
    }


def tail_text(path: Path | None, *, max_bytes: int = 8192, max_lines: int = 40) -> str:
    """Read the last ``max_lines`` lines (up to ``max_bytes``) of a log file."""
    if path is None or not Path(path).is_file():
        return ""
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(raw.splitlines()[-max_lines:])


def get_daily_run_status(
    reports_root: Path,
    *,
    available_targets: list[dict[str, Any]] | None = None,
    defaults_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect active daily run lock/state file and build live status payload."""
    root = Path(reports_root).resolve()
    state = _read_json_safe(root / STATE_FILENAME)
    state_dict = state if isinstance(state, dict) else {}
    lock_held = task_store.is_file_locked_ro(root / LOCK_FILENAME)
    pid_live = task_store.pid_alive(state_dict.get("pid"))
    active = bool(state_dict.get("status") == "running" and (lock_held or pid_live))
    batch_id = str(state_dict.get("batch_id") or "")
    log_path = Path(state_dict["log_path"]) if state_dict.get("log_path") else None
    targets: list[dict[str, Any]] = []
    if batch_id and (root / batch_id).is_dir():
        for sub in sorted((root / batch_id).iterdir(), key=lambda p: p.name):
            if sub.is_dir() and not sub.name.startswith("."):
                targets.append(inspect_target_dir(sub, suite_active=active))
    payload: dict[str, Any] = {
        "active": active,
        "status": "running" if active else str(state_dict.get("status") or "idle"),
        "batch_id": batch_id,
        "pid": state_dict.get("pid") if active else None,
        "started_at": state_dict.get("started_at", ""),
        "triggered_by": state_dict.get("triggered_by", ""),
        "trigger_source": state_dict.get("trigger_source", ""),
        "deadline_at": state_dict.get("deadline_at", ""),
        "targets": targets,
        "log_tail": tail_text(log_path) if active else "",
    }
    if available_targets is not None:
        payload["available_targets"] = available_targets
    if defaults_meta:
        payload.update(defaults_meta)
    return payload
