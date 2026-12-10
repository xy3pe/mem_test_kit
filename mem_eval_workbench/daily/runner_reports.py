"""Post-run webhook notification, paired regression alerts, status finalization, and rebuilds."""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.response_transport import should_trust_env
from mem_eval_workbench.daily.runner_index import summarize_report_for_index, write_daily_index
from mem_eval_workbench.reporting.daily_report import generate_report_for_run
from mem_eval_workbench.reporting.diff import (
    build_regression_webhook_payload,
    diff_runs,
    write_daily_diff,
)
from mem_eval_workbench.reporting.summary import generate_daily_summary
from mem_eval_workbench.reporting.trend import build_daily_trend, write_daily_trend

_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def write_suite_trend(reports_root: Path) -> dict[str, str]:
    """Rebuild and atomically write ``daily-trend.{json,md,html}`` under ``reports_root``."""
    root = Path(reports_root).resolve()
    trend = build_daily_trend(root)
    return write_daily_trend(trend, root)


def notify_webhook(
    url: str, *, payload: dict[str, Any], timeout_seconds: float = 10.0
) -> dict[str, Any]:
    """POST JSON notification ``payload`` to an HTTP(S) webhook URL."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {
            "sent": False,
            "error": f"ValueError: unsupported webhook URL scheme {parsed.scheme!r}",
        }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        opener = (
            urllib.request.build_opener()
            if should_trust_env(url)
            else urllib.request.build_opener(urllib.request.ProxyHandler({}))
        )
        with opener.open(req, timeout=timeout_seconds) as resp:
            return {"sent": True, "status_code": int(resp.status)}
    except Exception as exc:  # noqa: BLE001
        return {"sent": False, "error": f"{type(exc).__name__}: {exc}"}


def _select_prior_row(
    all_rows: list[Any], cur_idx: int, cur_row: Mapping[str, Any], cur_rel: str
) -> dict[str, Any] | None:
    group_key = (
        str(cur_row.get("subject_id") or ""),
        str(cur_row.get("config_group") or ""),
        str(cur_row.get("selection_key") or ""),
    )
    cur_date = str(cur_row.get("run_date") or "")
    prior_before: list[dict[str, Any]] = []
    for i in range(cur_idx):
        cand = all_rows[i]
        if not isinstance(cand, dict) or cand.get("is_custom_branch"):
            continue
        if cand.get("run_dir") == cur_rel:
            continue
        cand_key = (
            str(cand.get("subject_id") or ""),
            str(cand.get("config_group") or ""),
            str(cand.get("selection_key") or ""),
        )
        if cand_key != group_key:
            continue
        if (
            _safe_nonneg_int(cand.get("succeeded_questions")) > 0
            and str(cand.get("run_date") or "") <= cur_date
        ):
            prior_before.append(cand)
    if not prior_before:
        return None
    complete_priors = [row for row in prior_before if row.get("is_complete")]
    return complete_priors[-1] if complete_priors else prior_before[-1]


def evaluate_post_run_regressions(
    reports_root: Path,
    date_dir: Path,
    entries: Sequence[Mapping[str, Any]],
    *,
    max_score_drop_pct: float = 2.0,
) -> list[dict[str, Any]]:
    """Compare each finished target against its latest prior run and emit regression alerts."""
    trend_path = reports_root / "daily-trend.json"
    if not trend_path.is_file():
        return []
    try:
        trend_doc = json.loads(trend_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    all_rows = trend_doc.get("rows") if isinstance(trend_doc, dict) else None
    if not isinstance(all_rows, list) or not all_rows:
        return []

    alerts: list[dict[str, Any]] = []
    root_resolved = reports_root.resolve()
    date_resolved = date_dir.resolve()
    for entry in entries:
        if not entry.get("report_json"):
            continue
        try:
            cur_dir = (date_resolved / str(entry["output_dir"])).resolve()
            cur_rel = os.path.relpath(cur_dir, root_resolved)
            cur_idx, cur_row = next(
                (
                    (i, row)
                    for i, row in enumerate(all_rows)
                    if isinstance(row, dict) and row.get("run_dir") == cur_rel
                ),
                (len(all_rows), None),
            )
            if cur_row is None or cur_row.get("is_custom_branch"):
                continue
            prev_row = _select_prior_row(all_rows, cur_idx, cur_row, cur_rel)
            if prev_row is None:
                continue
            prev_dir = (root_resolved / str(prev_row["run_dir"])).resolve()
            diff_doc = diff_runs(prev_dir, cur_dir, max_score_drop_pct=max_score_drop_pct)
            if diff_doc.get("regression_gate", {}).get("passed", True):
                continue
            diff_paths = write_daily_diff(diff_doc, cur_dir, stem="regression-diff")
            payload = build_regression_webhook_payload(diff_doc, diff_paths=diff_paths)
            payload["target_id"] = str(entry.get("target_id") or "")
            payload["base_run_dir"] = str(prev_row.get("run_dir") or "")
            payload["head_run_dir"] = cur_rel
            alerts.append(payload)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return alerts


def finalize_stale_run_status(
    out_dir: Path,
    *,
    status: str,
    elapsed_seconds: float,
    error: str | None = None,
) -> None:
    """Ensure ``run-status.json`` never stays frozen in running/preflight after process exit."""
    status_path = out_dir / "run-status.json"
    if not status_path.is_file():
        return
    try:
        doc = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(doc, dict):
        return
    raw_state = str(doc.get("state") or "").strip().lower()
    if raw_state not in {"", "running", "preflight"}:
        return
    terminal = "interrupted" if status in {"interrupted", "time_boxed"} else "failed"
    doc["state"] = terminal
    doc["completion_reason"] = terminal
    doc["updated_at"] = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    doc["elapsed_seconds"] = round(max(0.0, float(elapsed_seconds)), 2)
    if not doc.get("note"):
        doc["note"] = (
            "评测进程已中断；保留本次运行产物。"
            if terminal == "interrupted"
            else str(error or "评测执行失败。")
        )
    try:
        atomic_write_json(status_path, doc, mode=0o644)
    except OSError:
        return


def rebuild_reports_in_date_dir(
    date_dir: Path,
    *,
    frozen_dir: Path | None = None,
) -> dict[str, Any]:
    """Offline rebuild of all subject reports, daily summary, index, and trend."""
    date_dir = date_dir.resolve()
    entries = []
    for child in sorted(date_dir.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        has_artifacts = (
            (child / "run-spec.json").is_file()
            or (child / "artifacts/canonical/histories").is_dir()
            or (child / "identity.json").is_file()
        )
        if not has_artifacts:
            continue
        report, _paths = generate_report_for_run(child, frozen_dir=frozen_dir)
        acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
        ok = acc["succeeded_questions"] == acc["planned_questions"] and acc["planned_questions"] > 0
        entries.append(
            summarize_report_for_index(
                child,
                date_dir=date_dir,
                target_id=child.name,
                status="succeeded" if ok else "completed_with_errors",
                meta={"exit_code": 0 if ok else 1},
            )
        )
    _summary_doc, summary_paths = generate_daily_summary(date_dir, run_date=date_dir.name)
    index_paths = write_daily_index(date_dir, run_date=date_dir.name, entries=entries)
    trend_paths = write_suite_trend(date_dir.parent) if _DATE_DIR_RE.match(date_dir.name) else None
    return {
        "date_dir": str(date_dir),
        "rebuilt": len(entries),
        "index": index_paths,
        "summary": summary_paths,
        "trend": trend_paths,
    }


__all__ = [
    "evaluate_post_run_regressions",
    "finalize_stale_run_status",
    "notify_webhook",
    "rebuild_reports_in_date_dir",
    "write_suite_trend",
]
