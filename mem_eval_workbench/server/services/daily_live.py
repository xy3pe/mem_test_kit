"""Live daily suite execution progress, job status, and log tail inspection."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.common.repo_url import short_repo_label
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.routine_origin import batch_origin
from mem_eval_workbench.reporting.migrations import is_report_official_main, is_smoke_run
from mem_eval_workbench.server.services import task_store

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


@lru_cache(maxsize=512)
def _cached_job_progress(
    db_str: str, mtime_ns: int, size: int, wal_mtime_ns: int, wal_size: int
) -> dict[str, dict[str, int]]:
    del mtime_ns, size, wal_mtime_ns, wal_size
    counts: dict[str, dict[str, int]] = {}
    try:
        conn = sqlite3.connect(f"file:{db_str}?mode=ro", uri=True, timeout=0.5)
        try:
            cur = conn.execute(
                "SELECT kind, status, COUNT(*) FROM evaluation_jobs GROUP BY kind, status"
            )
            for kind, status, cnt in cur.fetchall():
                bucket = counts.setdefault(str(kind), {"total": 0, "succeeded": 0, "running": 0})
                val = int(cnt)
                bucket[str(status)] = bucket.get(str(status), 0) + val
                bucket["total"] += val
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return counts


def read_job_progress(run_dir: Path) -> dict[str, dict[str, int]]:
    """Inspect SQLite ``evaluation_jobs`` progress counters under ``runtime/run_store.sqlite3``."""
    db_path = Path(run_dir) / "runtime" / "run_store.sqlite3"
    try:
        st = db_path.stat()
    except OSError:
        return {}
    try:
        wst = db_path.with_name(f"{db_path.name}-wal").stat()
        wal_sig = (wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = (0, 0)
    cached = _cached_job_progress(
        str(db_path.resolve()), st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1]
    )
    return {k: dict(v) for k, v in cached.items()}


def normalize_cache_section(sec6: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize report section 6 cache stats into UI-expected ``{llm, embedding}`` shape."""
    if not isinstance(sec6, Mapping) or not sec6:
        return {}
    out: dict[str, Any] = {}
    llm_c = sec6.get("llm_cache") if isinstance(sec6.get("llm_cache"), Mapping) else {}
    if llm_c.get("hit_rate_percent") is not None:
        out["llm"] = {
            "hits": int(llm_c.get("hits") or 0),
            "total": int(llm_c.get("lookups") or llm_c.get("total") or 0),
            "hit_rate_percent": float(llm_c["hit_rate_percent"]),
        }
    emb_c = sec6.get("embedding_cache") if isinstance(sec6.get("embedding_cache"), Mapping) else {}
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


def read_cache_summary(run_dir: Path) -> dict[str, Any]:
    """Read normalized cache hit summary from a finished report if present."""
    report = _read_json_safe(Path(run_dir) / "daily_eval_report.json")
    if isinstance(report, Mapping):
        sec6 = report.get("6_cache_hit_rate_stats") or report.get("6_cache_and_transport_summary")
        if isinstance(sec6, Mapping):
            return normalize_cache_section(sec6)
    return {}


def aggregate_cache(targets: list[Mapping[str, Any]]) -> dict[str, Any]:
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


def _extract_report_fields(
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
        s3.get("overall_accuracy")
        if isinstance(s3, Mapping) and isinstance(s3.get("overall_accuracy"), Mapping)
        else {}
    )
    lp = (
        s5.get("latency_profile")
        if isinstance(s5, Mapping) and isinstance(s5.get("latency_profile"), Mapping)
        else {}
    )
    sel = (
        s1.get("selection")
        if isinstance(s1, Mapping) and isinstance(s1.get("selection"), Mapping)
        else {}
    )
    spec_subj = spec_doc.get("subject") if isinstance(spec_doc.get("subject"), Mapping) else {}
    spec_cg = (
        spec_doc.get("config_group") if isinstance(spec_doc.get("config_group"), Mapping) else {}
    )
    prof_meta = (
        s2.get("profile_metadata")
        if isinstance(s2.get("profile_metadata"), Mapping)
        else (
            spec_cg.get("profile_metadata")
            if isinstance(spec_cg.get("profile_metadata"), Mapping)
            else {}
        )
    )
    subject_id = str(s1.get("subject_id") or spec_subj.get("subject_id") or "")
    subject_name = str(s1.get("subject_name") or spec_subj.get("subject_name") or tdir_name)
    config_group = str(s2.get("config_group") or spec_cg.get("name") or "")
    repo_url = str(
        s1.get("sut_repo") or s1.get("repository") or spec_subj.get("repository") or ""
    ).strip()
    sut_ref = str(s1.get("ref") or s1.get("sut_branch") or spec_subj.get("ref") or "").strip()
    sut_mr = str(s1.get("sut_mr") or spec_subj.get("sut_mr") or "").strip()
    commit = str(s1.get("commit") or spec_subj.get("commit") or "")[:12]
    selection_key = str((sel or {}).get("selection_key") or "")
    planned = acc.get("planned_questions") if isinstance(acc, Mapping) else None
    succeeded = acc.get("succeeded_questions") if isinstance(acc, Mapping) else None
    score = acc.get("overall_mean_score_percent") if isinstance(acc, Mapping) else None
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
            s2.get("primary_cutoff") or s3.get("primary_cutoff") or spec_cg.get("primary_cutoff")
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


@lru_cache(maxsize=512)
def _cached_report_extracted(
    report_str: str,
    mtime_ns: int,
    size: int,
    tdir_name: str,
) -> dict[str, Any] | None:
    del mtime_ns, size
    report = _read_json_safe(Path(report_str))
    if not isinstance(report, Mapping):
        return None
    return _extract_report_fields(report, {}, tdir_name)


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
        else _extract_report_fields(None, spec_map, tdir.name)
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
    pid_live = task_store.pid_alive(state_dict.get("pid"))
    active = bool(state_dict.get("status") == "running" and (lock_held or pid_live))
    batch_id = str(state_dict.get("batch_id") or "")
    log_path = Path(state_dict["log_path"]) if state_dict.get("log_path") else None
    targets: list[dict[str, Any]] = []
    if batch_id and (root / batch_id).is_dir():
        for sub in sorted((root / batch_id).iterdir(), key=lambda p: p.name):
            if sub.is_dir() and not sub.name.startswith("."):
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
    status_val = "running" if active else str(state_dict.get("status") or "idle")
    routine_plan, routine_trigger = batch_origin(state_dict) if state_dict else ("", "")
    payload: dict[str, Any] = {
        "active": active,
        "status": status_val,
        "phase": "running" if active else status_val,
        "can_stop": bool(active and state_dict.get("pid")),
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
    meta_src = (
        suite_meta.get("sut_source") if isinstance(suite_meta.get("sut_source"), Mapping) else {}
    )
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
