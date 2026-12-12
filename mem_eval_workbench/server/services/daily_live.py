"""Live daily suite execution progress, job status, and log tail inspection."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.common.repo_url import short_repo_label
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.routine_origin import batch_origin
from mem_eval_workbench.server.services import task_store
from mem_eval_workbench.server.services.job_progress import read_job_progress
from mem_eval_workbench.server.services.report_projection import (
    extract_report_fields,
    read_daily_report_summary,
)

STATE_FILENAME = ".daily-trigger-state.json"
LOCK_FILENAME = ".daily-trigger.lock"
_CLOCK_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def parse_iso_epoch(raw: str) -> float | None:
    """Parse an ISO-8601 timestamp string into a POSIX epoch float or None."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def compute_remaining_seconds(
    deadline_at: str,
    *,
    started_epoch: float | None = None,
    now_epoch: float | None = None,
) -> int | None:
    """Compute remaining seconds until an ``HH:MM`` Asia/Shanghai deadline."""
    match = _CLOCK_HHMM_RE.fullmatch(str(deadline_at or "").strip())
    if not match:
        return None
    now_ts = time.time() if now_epoch is None else now_epoch
    base_ts = started_epoch if started_epoch is not None else now_ts
    base_dt = datetime.fromtimestamp(base_ts, tz=SHANGHAI_TZ)
    candidate = base_dt.replace(
        hour=int(match.group(1)),
        minute=int(match.group(2)),
        second=0,
        microsecond=0,
    )
    if candidate.timestamp() <= base_ts:
        candidate += timedelta(days=1)
    return max(0, int(candidate.timestamp() - now_ts))


def aggregate_cache(targets: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate LLM and embedding cache hit counters across a list of target payloads."""
    lh = lt = eh = et = 0
    for target in targets:
        cache = target.get("cache")
        if not isinstance(cache, Mapping):
            continue
        llm_c = cache.get("llm")
        if isinstance(llm_c, Mapping):
            lh += int(llm_c.get("hits") or 0)
            lt += int(llm_c.get("total") or 0)
        emb_c = cache.get("embedding")
        if isinstance(emb_c, Mapping):
            eh += int(emb_c.get("hits") or 0)
            et += int(emb_c.get("total") or 0)
    out: dict[str, Any] = {}
    if lt > 0:
        out["llm"] = {"hits": lh, "total": lt, "hit_rate_percent": round(100.0 * lh / lt, 1)}
    if et > 0:
        out["embedding"] = {"hits": eh, "total": et, "hit_rate_percent": round(100.0 * eh / et, 1)}
    return out


@lru_cache(maxsize=512)
def _cached_report_extracted(
    report_str: str,
    mtime_ns: int,
    size: int,
    tdir_name: str,
) -> dict[str, Any] | None:
    del mtime_ns, size
    report = read_daily_report_summary(Path(report_str))
    if not isinstance(report, Mapping):
        return None
    return extract_report_fields(report, {}, tdir_name)


def _resolve_target_state(
    tdir: Path,
    *,
    has_report: bool,
    suite_active: bool,
    status_doc: Mapping[str, Any],
    context: Mapping[str, Any] | None = None,
) -> tuple[bool, str, str]:
    ctx = context or {}
    locked = task_store.is_file_locked_ro(tdir / ".daily-run.lock")
    raw_state = str(status_doc.get("state") or status_doc.get("completion_reason") or "").strip()
    is_running = bool(
        locked or (suite_active and not has_report and raw_state in {"", "running", "preflight"})
    )
    idx_status = str(ctx.get("index_status") or "").strip().lower()
    planned = ctx.get("planned")
    succeeded = ctx.get("succeeded")
    zero_succeeded_report = (
        has_report
        and isinstance(planned, int)
        and planned > 0
        and isinstance(succeeded, int)
        and succeeded == 0
    )
    if is_running:
        return True, "running", "running"
    if idx_status in {"failed", "time_boxed", "skipped_time_boxed", "stopped", "interrupted"}:
        return False, idx_status, idx_status
    if zero_succeeded_report:
        return False, "failed", "failed"
    if has_report or idx_status == "succeeded":
        return False, "succeeded", "completed"
    if raw_state in {"failed", "time_boxed", "skipped_time_boxed", "stopped", "interrupted"}:
        return False, raw_state, raw_state
    status = "queued" if suite_active else "incomplete"
    state = raw_state or ("pending" if suite_active else "incomplete")
    return False, status, state


def inspect_target_dir(
    target_dir: Path,
    *,
    suite_active: bool = False,
    batch_id: str = "",
    index_entry: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize one target subdirectory inside a daily batch directory."""
    tdir = Path(target_dir)
    report_path = tdir / "daily_eval_report.json"
    spec_doc = _read_json_safe(tdir / "run-spec.json")
    status_doc = _read_json_safe(tdir / "run-status.json")
    timing_doc = _read_json_safe(tdir / "timing.json")
    spec_map = spec_doc if isinstance(spec_doc, Mapping) else {}
    status_map = status_doc if isinstance(status_doc, Mapping) else {}
    timing_map = timing_doc if isinstance(timing_doc, Mapping) else {}

    cached_fields: dict[str, Any] | None = None
    try:
        rst = report_path.stat()
    except OSError:
        rst = None
    if rst is not None:
        cached_fields = _cached_report_extracted(
            str(report_path.resolve()), rst.st_mtime_ns, rst.st_size, tdir.name
        )
    has_report = cached_fields is not None
    has_html = (tdir / "daily_eval_report.html").is_file()
    has_md = (tdir / "daily_eval_report.md").is_file()
    fields = (
        dict(cached_fields)
        if cached_fields is not None
        else extract_report_fields(None, spec_map, tdir.name)
    )
    if index_entry:
        if fields["planned"] is None and index_entry.get("planned_questions") is not None:
            fields["planned"] = index_entry.get("planned_questions")
        if fields["succeeded"] is None and index_entry.get("succeeded_questions") is not None:
            fields["succeeded"] = index_entry.get("succeeded_questions")
        if fields["score"] is None and index_entry.get("overall_mean_score_percent") is not None:
            fields["score"] = index_entry.get("overall_mean_score_percent")
    is_running, status, state = _resolve_target_state(
        tdir,
        has_report=has_report,
        suite_active=suite_active,
        status_doc=status_map,
        context={
            "index_status": (index_entry or {}).get("status"),
            "planned": fields["planned"],
            "succeeded": fields["succeeded"],
        },
    )
    progress = read_job_progress(tdir)
    started_at = str(
        timing_map.get("started_at")
        or status_map.get("started_at")
        or fields["report_started_at"]
        or ""
    )
    finished_at = (
        ""
        if is_running
        else str(
            timing_map.get("finished_at")
            or status_map.get("finished_at")
            or fields["report_finished_at"]
            or ""
        )
    )
    url_base = f"/daily-reports/{batch_id}/{tdir.name}" if batch_id else ""
    cache_stats = fields["cache"]
    elapsed_raw = (index_entry or {}).get("elapsed_seconds")
    target_elapsed = float(elapsed_raw) if isinstance(elapsed_raw, (int, float)) else None
    return {
        "id": tdir.name,
        "name": fields["subject_name"],
        "run_name": tdir.name,
        "batch_id": batch_id,
        "run_dir": f"{batch_id}/{tdir.name}" if batch_id else tdir.name,
        "target_id": fields["target_id"],
        "subject_id": fields["subject_id"],
        "subject_name": fields["subject_name"],
        "config_group": fields["config_group"],
        "repository": fields["repository"],
        "repo_label": fields["repo_label"],
        "sut_ref": fields["sut_ref"],
        "sut_mr": fields["sut_mr"],
        "commit": fields["commit"],
        "selection_key": fields["selection_key"],
        "cutoff": fields["cutoff"],
        "is_official_main": fields["is_official_main"],
        "is_smoke": fields["is_smoke"],
        "is_formal_daily": fields["is_formal_daily"],
        "profile_id": fields["profile_id"],
        "status": status,
        "state": state,
        "is_running": is_running,
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_seconds": target_elapsed,
        "has_report": has_report,
        "has_html": has_html,
        "has_md": has_md,
        "html_url": f"{url_base}/daily_eval_report.html" if (url_base and has_html) else "",
        "json_url": f"{url_base}/daily_eval_report.json" if (url_base and has_report) else "",
        "md_url": f"{url_base}/daily_eval_report.md" if (url_base and has_md) else "",
        "score": fields["score"],
        "planned": fields["planned"],
        "succeeded": fields["succeeded"],
        "ret_p50_ms": fields["ret_p50_ms"],
        "ret_p95_ms": fields["ret_p95_ms"],
        "write_p50_ms": fields["write_p50_ms"],
        "e2e_p50_s": fields["e2e_p50_s"],
        "progress": progress,
        "jobs": progress,
        "cache": cache_stats,
        "cache_summary": cache_stats,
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
    lock_held = task_store.is_file_locked_ro(root / LOCK_FILENAME) or task_store.is_file_locked_ro(
        root / ".daily-suite.lock"
    )
    if state_dict.get("status") == "starting":
        receipt = _read_json_safe(root / ".daily-spawn.json")
        if isinstance(receipt, dict) and receipt.get("instance_id") == state_dict.get(
            "instance_id"
        ):
            state_dict = receipt
    pid_live = task_store.process_matches(state_dict)
    phase = str(state_dict.get("status") or "idle")
    if lock_held and not pid_live and phase not in {"stopping", "finalizing", "starting"}:
        phase = "unknown"
    active = lock_held or pid_live or phase == "starting"
    batch_id = str(state_dict.get("batch_id") or "")
    if Path(batch_id).name != batch_id or batch_id == "..":
        batch_id = ""
    log_path = None
    targets: list[dict[str, Any]] = []
    batch_dir = root / batch_id
    if batch_id and not batch_dir.is_symlink() and batch_dir.is_dir():
        log = batch_dir / "daily-trigger.log"
        if not log.is_symlink():
            log_path = log
        for sub in sorted(batch_dir.iterdir(), key=lambda p: p.name):
            if sub.is_dir() and not sub.is_symlink() and not sub.name.startswith("."):
                targets.append(inspect_target_dir(sub, suite_active=active, batch_id=batch_id))
    started_at = str(state_dict.get("started_at") or "")
    deadline_at = str(state_dict.get("deadline_at") or "")
    started_ep = parse_iso_epoch(started_at)
    elapsed_seconds = max(0, int(time.time() - started_ep)) if (active and started_ep) else None
    remaining_seconds = (
        compute_remaining_seconds(deadline_at, started_epoch=started_ep)
        if (active and deadline_at)
        else None
    )
    status_val = phase if active else "idle"
    routine_plan, routine_trigger = batch_origin(state_dict) if state_dict else ("", "")
    payload: dict[str, Any] = {
        "active": active,
        "status": status_val,
        "phase": status_val,
        "instance_id": state_dict.get("instance_id") or state_dict.get("started_at") or "",
        "can_stop": bool(pid_live and phase == "running"),
        "batch_id": batch_id,
        "pid": state_dict.get("pid") if active else None,
        "started_at": started_at,
        "elapsed_seconds": elapsed_seconds,
        "triggered_by": state_dict.get("triggered_by", ""),
        "trigger_source": state_dict.get("trigger_source", ""),
        "routine_plan": routine_plan,
        "trigger": routine_trigger,
        "deadline_at": deadline_at,
        "remaining_seconds": remaining_seconds,
        "is_official_main": bool(state_dict.get("is_official_main", True)),
        "is_sweep": bool(state_dict.get("is_sweep", False)),
        "sampling_preset": str(state_dict.get("sampling_preset") or "daily_1152"),
        "sut_source": dict(state_dict.get("sut_source") or {}),
        "cache": aggregate_cache(targets),
        "targets": targets,
        "log_tail": tail_text(log_path) if active else "",
    }
    if available_targets is not None:
        payload["available_targets"] = available_targets
    if defaults_meta:
        payload.update(defaults_meta)
    return payload


def resolve_batch_sut_source(
    suite_meta: Mapping[str, Any],
    targets: list[dict[str, Any]],
) -> dict[str, str]:
    """Assemble normalized ``sut_source`` metadata for a daily batch summary."""
    meta_src = suite_meta["sut_source"] if isinstance(suite_meta.get("sut_source"), Mapping) else {}
    agent_targets = [t for t in targets if t.get("subject_id") == "agent_memory"]
    src_t = agent_targets[0] if agent_targets else (targets[0] if targets else {})
    repo_url = str(
        meta_src.get("repo_url") or suite_meta.get("sut_repo") or src_t.get("repository") or ""
    ).strip()
    ref = str(
        meta_src.get("ref") or suite_meta.get("sut_ref") or src_t.get("sut_ref") or ""
    ).strip()
    sut_mr = str(
        meta_src.get("sut_mr") or suite_meta.get("sut_mr") or src_t.get("sut_mr") or ""
    ).strip()
    commit = str(meta_src.get("commit") or src_t.get("commit") or "").strip()
    repo_label = str(meta_src.get("repo_label") or (short_repo_label(repo_url) if repo_url else ""))
    return {
        "repo_url": repo_url,
        "repo_label": repo_label,
        "ref": ref,
        "sut_mr": sut_mr,
        "commit": commit,
        "short_commit": commit[:12],
    }


def resolve_batch_timing(
    is_active: bool,
    suite_meta: Mapping[str, Any],
    targets: list[dict[str, Any]],
    active_status: Mapping[str, Any] | None,
    *,
    suite_index: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve ``started_at``, ``ended_at``, ``elapsed_seconds``, and deadline fields."""
    live_map = active_status if (is_active and isinstance(active_status, Mapping)) else {}
    started_list = sorted(str(t.get("started_at") or "") for t in targets if t.get("started_at"))
    finished_list = sorted(str(t.get("finished_at") or "") for t in targets if t.get("finished_at"))
    started_at = str(
        live_map.get("started_at")
        or suite_meta.get("started_at")
        or (started_list[0] if started_list else "")
    )
    index_ended = str((suite_index or {}).get("generated_at") or "")
    ended_at = "" if is_active else (finished_list[-1] if finished_list else index_ended)
    elapsed_seconds = live_map.get("elapsed_seconds") if is_active else None
    if elapsed_seconds is None and started_at and ended_at:
        s_ep = parse_iso_epoch(started_at)
        e_ep = parse_iso_epoch(ended_at)
        if s_ep is not None and e_ep is not None and e_ep >= s_ep:
            elapsed_seconds = max(0, int(e_ep - s_ep))
    if elapsed_seconds is None and not is_active:
        dur_vals = [
            float(t["elapsed_seconds"])
            for t in targets
            if isinstance(t.get("elapsed_seconds"), (int, float))
        ]
        if dur_vals:
            elapsed_seconds = max(0, int(round(sum(dur_vals))))
    deadline_at = str(live_map.get("deadline_at") or suite_meta.get("deadline_at") or "")
    remaining_seconds = live_map.get("remaining_seconds") if is_active else None
    return {
        "started_at": started_at,
        "ended_at": ended_at,
        "elapsed_seconds": elapsed_seconds,
        "deadline_at": deadline_at,
        "remaining_seconds": remaining_seconds,
    }
