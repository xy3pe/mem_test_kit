"""Daily evaluation report catalog, summary caching, baseline matching, and run indexing."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.common.repo_url import short_repo_label
from mem_eval_workbench.daily.routine_origin import PLAN_WEEKLY, batch_kind, batch_origin
from mem_eval_workbench.reporting.migrations import is_report_official_main, is_smoke_run
from mem_eval_workbench.reporting.trend import build_period_trend
from mem_eval_workbench.reporting.trend_order import config_sort_key
from mem_eval_workbench.server.services import daily_live
from mem_eval_workbench.server.services.report_projection import read_daily_report_summary

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")
RUN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")


def is_smoke_or_mini_run(run_name: str, selection_key: str = "", planned: Any = None) -> bool:
    """Return True if a run represents a smoke/mini/targeted subset rather than formal daily."""
    return bool(
        is_smoke_run(
            selection_key=selection_key,
            run_dir_name=run_name,
            planned_questions=planned,
        )
    )


def _stat_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


@lru_cache(maxsize=2048)
def _parse_report_entry(
    jpath_str: str,
    day_name: str,
    sub_name: str,
    mtime_ns: int,
    size: int,
) -> dict[str, Any] | None:
    del mtime_ns, size
    doc = read_daily_report_summary(Path(jpath_str))
    if not doc:
        return None
    s1 = doc["1_test_subject"] if isinstance(doc.get("1_test_subject"), dict) else {}
    s2 = doc["2_config_group"] if isinstance(doc.get("2_config_group"), dict) else {}
    s3 = (
        doc["3_question_results_and_accuracy"]
        if isinstance(doc.get("3_question_results_and_accuracy"), dict)
        else {}
    )
    s4 = (
        doc["4_question_token_usage_by_stage"]
        if isinstance(doc.get("4_question_token_usage_by_stage"), dict)
        else {}
    )
    s5 = (
        doc["5_question_duration_by_stage"]
        if isinstance(doc.get("5_question_duration_by_stage"), dict)
        else {}
    )
    acc = s3["overall_accuracy"] if isinstance(s3.get("overall_accuracy"), dict) else {}
    sel = s1["selection"] if isinstance(s1.get("selection"), dict) else {}
    lp = s5["latency_profile"] if isinstance(s5.get("latency_profile"), dict) else {}
    tot = s4["totals_by_stage"] if isinstance(s4.get("totals_by_stage"), dict) else {}
    repo_url = str(s1.get("sut_repo") or s1.get("repository") or "").strip()
    selection_key = str(sel.get("selection_key") or "")
    planned = acc.get("planned_questions")
    official = bool(is_report_official_main(s1))
    smoke = is_smoke_or_mini_run(sub_name, selection_key, planned)
    return {
        "date": day_name,
        "run_name": sub_name,
        "run_dir": f"{day_name}/{sub_name}",
        "subject_id": str(s1.get("subject_id") or ""),
        "subject_name": str(s1.get("subject_name") or sub_name),
        "config_group": str(s2.get("config_group") or ""),
        "repository": repo_url,
        "repo_label": short_repo_label(repo_url) if repo_url else "",
        "sut_ref": str(s1.get("ref") or s1.get("sut_branch") or "").strip(),
        "sut_mr": str(s1.get("sut_mr") or "").strip(),
        "is_official_main": official,
        "is_smoke": smoke,
        "is_formal_daily": bool(official and not smoke),
        "commit": str(s1.get("commit") or "")[:12],
        "selection_key": selection_key,
        "cutoff": s2.get("primary_cutoff") or s3.get("primary_cutoff"),
        "score": acc.get("overall_mean_score_percent"),
        "succeeded": acc.get("succeeded_questions"),
        "planned": planned,
        "ret_p50_ms": ((lp.get("retrieval") or {}).get("net_ms") or {}).get("p50"),
        "ret_p95_ms": ((lp.get("retrieval") or {}).get("net_ms") or {}).get("p95"),
        "write_p50_ms": ((lp.get("write") or {}).get("add_ack_ms") or {}).get("p50"),
        "e2e_p50_s": ((lp.get("user_e2e") or {}).get("net_seconds") or {}).get("p50"),
        "llm_total_tokens": (tot.get("all_llm") or {}).get("total_tokens"),
        "llm_logical_tokens": (tot.get("all_llm") or {}).get("logical_total_tokens"),
    }


def _profile_suite_batch_ids(task_root: Path | None) -> set[str]:
    if task_root is None or not Path(task_root).is_dir():
        return set()
    out: set[str] = set()
    for tfile in Path(task_root).glob("*/task.json"):
        try:
            doc = json.loads(tfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(doc, dict)
            and str(doc.get("trigger_source") or "").strip() == "profile_suite"
        ):
            bid = str(doc.get("daily_batch_id") or "").strip()
            if bid:
                out.add(bid)
    return out


def _batch_suite_non_official(doc: Mapping[str, Any]) -> bool:
    return (
        batch_origin(doc)[0] == PLAN_WEEKLY
        or doc.get("trigger_source") == "profile_suite"
        or doc.get("is_official_main") is False
    )


def _batch_report_entries(day_dir: Path) -> list[dict[str, Any]]:
    raw_entries: list[dict[str, Any]] = []
    for sub in sorted(day_dir.iterdir(), key=lambda p: p.name):
        if not sub.is_dir() or not RUN_NAME_RE.fullmatch(sub.name):
            continue
        jpath = sub / "daily_eval_report.json"
        if sub.is_symlink() or jpath.is_symlink():
            continue
        mtime_ns, size = _stat_sig(jpath)
        if size == 0:
            continue
        cached = _parse_report_entry(str(jpath), day_dir.name, sub.name, mtime_ns, size)
        if cached is None:
            continue
        entry = dict(cached)
        entry["has_html"] = (sub / "daily_eval_report.html").is_file()
        raw_entries.append(entry)
    return raw_entries


def daily_reports_catalog(
    reports_dir: Path,
    *,
    official_only: bool = False,
    weekly_only: bool = False,
    task_root: Path | None = None,
) -> dict[str, Any]:
    """Scan ``reports_dir`` and return structured daily report days and runs."""
    root = Path(reports_dir).resolve()
    if not root.is_dir():
        return {"available": False, "reports_dir": str(root), "has_trend": False, "days": []}
    non_official = _profile_suite_batch_ids(task_root)
    days: list[dict[str, Any]] = []
    for day_dir in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if day_dir.is_symlink() or not day_dir.is_dir() or not DATE_DIR_RE.fullmatch(day_dir.name):
            continue
        meta = _load_suite_meta(day_dir)
        if weekly_only and (
            batch_kind(meta, is_formal_daily=False) != "weekly_routine"
            or day_dir.name in non_official
        ):
            continue
        excluded = day_dir.name in non_official or _batch_suite_non_official(meta)
        if official_only and not weekly_only and excluded:
            continue
        raw_entries = _batch_report_entries(day_dir)
        if not raw_entries:
            continue
        agent_entries = [e for e in raw_entries if e.get("subject_id") == "agent_memory"]
        all_non_off = bool(agent_entries) and all(
            not e.get("is_official_main", True) for e in agent_entries
        )
        if excluded or all_non_off:
            for item in raw_entries:
                item["is_official_main"] = False
                item["is_formal_daily"] = False
        if weekly_only:
            runs = [item for item in raw_entries if not item["is_smoke"]]
        else:
            runs = [item for item in raw_entries if not official_only or item["is_formal_daily"]]
        if runs:
            # The unfiltered catalog also feeds task baseline matching. Preserve its priority.
            if official_only or weekly_only:
                runs.sort(key=config_sort_key)
            days.append(
                {
                    "date": day_dir.name,
                    "has_summary": (day_dir / "daily-summary.html").is_file(),
                    "runs": runs,
                }
            )
    return {"available": True, "reports_dir": str(root), "has_trend": bool(days), "days": days}


def period_trend(root: Path, task_root: Path, *, weekly: bool) -> dict[str, Any]:
    """Build only the selected plan's series, keeping scheduled and manual reruns together."""
    root = root.resolve()
    catalog = daily_reports_catalog(
        root, official_only=not weekly, weekly_only=weekly, task_root=task_root
    )
    reports = {}
    for day in catalog["days"]:
        for row in day["runs"]:
            folder = root / row["run_dir"]
            doc = read_daily_report_summary(folder / "daily_eval_report.json")
            if doc:
                reports[folder] = doc
    return build_period_trend(root, reports, weekly=weekly)


def match_daily_baseline(
    folder: Path,
    task: Mapping[str, Any],
    daily_catalog: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Find the latest official main daily report matching a completed task's selection & cutoff."""
    if not task.get("has_report"):
        return None
    jpath = (Path(folder) / "run" / "daily_eval_report.json").resolve()
    doc = read_daily_report_summary(jpath)
    if not doc:
        return None
    s1 = doc.get("1_test_subject") or {}
    s2 = doc.get("2_config_group") or {}
    sel = s1.get("selection") or {}
    task_sel = str(sel.get("selection_key") or "").strip()
    task_cutoff = s2.get("primary_cutoff") or (task.get("config") or {}).get("cutoff")
    task_subject = str(
        s1.get("subject_id") or (task.get("config") or {}).get("subject_id") or "agent_memory"
    )
    candidates: list[dict[str, Any]] = []
    for day in daily_catalog.get("days") or ():
        for run in day.get("runs") or ():
            if run.get("is_official_main", True) and run.get("planned") and run.get("succeeded"):
                candidates.append(run)
    if not candidates:
        return None

    def _same_cut(run: Mapping[str, Any]) -> bool:
        return task_cutoff is None or run.get("cutoff") == task_cutoff

    def _is_exact_match(run: Mapping[str, Any]) -> bool:
        same_sel = bool(task_sel) and run.get("selection_key") == task_sel
        complete = run.get("succeeded") == run.get("planned")
        return run.get("subject_id") == task_subject and same_sel and _same_cut(run) and complete

    def _is_subject_match(run: Mapping[str, Any]) -> bool:
        return run.get("subject_id") == task_subject and _same_cut(run)

    matched = next((r for r in candidates if _is_exact_match(r)), None) or next(
        (r for r in candidates if _is_subject_match(r)),
        None,
    )
    if matched is None:
        return None
    date_part, run_part = matched["date"], matched["run_name"]
    return {
        "date": date_part,
        "run_name": run_part,
        "subject_name": matched["subject_name"],
        "config_group": matched["config_group"],
        "score": matched.get("score"),
        "cutoff": matched.get("cutoff"),
        "selection_key": matched.get("selection_key", ""),
        "diff_url": f"/task-vs-daily-diff/{task['id']}/{date_part}/{run_part}",
    }


def resolve_diff_cutoff(
    base_dir: Path,
    head_dir: Path,
    raw_cutoff: str | None,
) -> int | None:
    """Resolve optional ``?cutoff=`` or auto-select the highest common cutoff."""
    if raw_cutoff is not None and str(raw_cutoff).strip():
        txt = str(raw_cutoff).strip()
        if not txt.isdigit() or int(txt) <= 0:
            raise ValueError(f"无效的 cutoff 参数: {raw_cutoff!r}")
        return int(txt)
    bdoc = read_daily_report_summary(Path(base_dir) / "daily_eval_report.json")
    hdoc = read_daily_report_summary(Path(head_dir) / "daily_eval_report.json")
    if not bdoc or not hdoc:
        return None
    b_prim = (bdoc.get("3_question_results_and_accuracy") or {}).get("primary_cutoff")
    h_prim = (hdoc.get("3_question_results_and_accuracy") or {}).get("primary_cutoff")
    if b_prim == h_prim:
        return None
    b_raw = (bdoc.get("2_config_group") or {}).get("cutoffs") or ([b_prim] if b_prim else [])
    h_raw = (hdoc.get("2_config_group") or {}).get("cutoffs") or ([h_prim] if h_prim else [])
    b_cuts = {int(c) for c in b_raw if str(c).isdigit()}
    h_cuts = {int(c) for c in h_raw if str(c).isdigit()}
    common = sorted(b_cuts & h_cuts, reverse=True)
    return common[0] if common else None


def _load_suite_meta(day_dir: Path) -> dict[str, Any]:
    suite_meta_path = day_dir / ".console-suite" / "suite.json"
    if not suite_meta_path.is_file():
        return {}
    try:
        loaded = json.loads(suite_meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _load_suite_index(day_dir: Path) -> tuple[dict[str, Any], dict[str, Mapping[str, Any]]]:
    suite_index_path = day_dir / "daily-suite-index.json"
    if not suite_index_path.is_file():
        return {}, {}
    try:
        loaded = json.loads(suite_index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(loaded, dict):
        return {}, {}
    by_dir: dict[str, Mapping[str, Any]] = {}
    for row in loaded.get("reports") or ():
        if isinstance(row, Mapping):
            out_dir = str(row.get("output_dir") or row.get("target_id") or "").strip()
            if out_dir:
                by_dir[out_dir] = row
    return loaded, by_dir


def _resolve_batch_status(is_active: bool, targets: list[dict[str, Any]], completed: int) -> str:
    if is_active:
        return "running"
    if targets and completed == len(targets):
        return "succeeded"
    if any(t.get("status") in {"time_boxed", "skipped_time_boxed"} for t in targets):
        return "time_boxed"
    if completed > 0:
        return "partial"
    if any(t.get("status") == "failed" for t in targets):
        return "failed"
    return "failed" if targets else "incomplete"


def _build_batch_summary(
    day_dir: Path,
    *,
    active_batch_id: str,
    active_status: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    suite_meta = _load_suite_meta(day_dir)
    suite_index, index_by_dir = _load_suite_index(day_dir)
    is_active = day_dir.name == active_batch_id
    targets: list[dict[str, Any]] = []
    for sub in sorted(day_dir.iterdir(), key=lambda p: p.name):
        if not sub.is_dir() or not RUN_NAME_RE.fullmatch(sub.name):
            continue
        info = daily_live.inspect_target_dir(
            sub,
            suite_active=is_active,
            batch_id=day_dir.name,
            index_entry=index_by_dir.get(sub.name),
        )
        targets.append(info)

    trigger_source = str(suite_meta.get("trigger_source") or "daily")
    routine_plan, routine_trigger = batch_origin(suite_meta)
    is_sweep = bool(suite_meta.get("is_sweep", False))
    agent_targets = [t for t in targets if t.get("subject_id") == "agent_memory"]
    if (
        routine_plan == PLAN_WEEKLY
        or trigger_source == "profile_suite"
        or suite_meta.get("is_official_main") is False
    ):
        is_official_main = False
    elif agent_targets:
        is_official_main = all(t.get("is_official_main", True) for t in agent_targets)
    else:
        is_official_main = bool(suite_meta.get("is_official_main", True))

    all_smoke = bool(targets) and all(t.get("is_smoke") for t in targets)
    selection_keys = {t.get("selection_key") for t in targets}
    formal_preset = next(
        (f"daily_{size}" for size in (1152, 862) if f"daily-v1-{size}" in selection_keys),
        "daily_422",
    )
    sampling_preset = str(
        suite_meta.get("sampling_preset") or ("smoke_8" if all_smoke else formal_preset)
    )
    is_smoke = sampling_preset == "smoke_8" or (
        sampling_preset not in {"targeted", "custom"} and all_smoke
    )
    is_formal_daily = bool(is_official_main and not is_smoke and trigger_source != "profile_suite")
    completed_targets = sum(1 for t in targets if t.get("status") == "succeeded")
    report_count = sum(1 for t in targets if t.get("has_report"))
    status = _resolve_batch_status(is_active, targets, completed_targets)

    def _is_primary_baseline(item: Mapping[str, Any]) -> bool:
        return (
            item.get("subject_id") == "agent_memory"
            and item.get("config_group") == "baseline_top50"
            and item.get("score") is not None
        )

    primary_target = next(
        (t for t in targets if _is_primary_baseline(t)),
        next((t for t in targets if t.get("score") is not None), None),
    )
    has_summary = (day_dir / "daily-summary.html").is_file()
    timing = daily_live.resolve_batch_timing(
        is_active,
        suite_meta,
        targets,
        active_status,
        suite_index=suite_index or None,
    )
    live_map = active_status if (is_active and isinstance(active_status, Mapping)) else {}
    if live_map.get("phase") == "stopping":
        status = "stopping"
    cache_stats = (
        dict(live_map.get("cache") or {}) if is_active else daily_live.aggregate_cache(targets)
    )
    log_tail = (
        str(live_map.get("log_tail") or "")
        if is_active
        else daily_live.tail_text(day_dir / "daily-trigger.log")
    )
    return {
        "batch_id": day_dir.name,
        "date": day_dir.name,
        "kind": batch_kind(suite_meta, is_formal_daily=is_formal_daily),
        "routine_plan": routine_plan,
        "trigger": routine_trigger,
        "active": is_active,
        "instance_id": live_map.get("instance_id", "") if is_active else "",
        "can_stop": bool(live_map.get("can_stop", False)) if is_active else False,
        "status": status,
        "phase": str(live_map.get("phase") or "running") if is_active else status,
        "trigger_source": trigger_source,
        "triggered_by": str(suite_meta.get("triggered_by") or ""),
        "is_official_main": is_official_main,
        "is_smoke": is_smoke,
        "is_sweep": is_sweep,
        "is_formal_daily": is_formal_daily,
        "sampling_preset": sampling_preset,
        "has_summary": has_summary,
        "summary_url": f"/daily-reports/{day_dir.name}/daily-summary.html" if has_summary else "",
        "total_targets": len(targets),
        "completed_targets": completed_targets,
        "report_count": report_count,
        "primary_score": primary_target.get("score") if primary_target else None,
        "sut_source": daily_live.resolve_batch_sut_source(suite_meta, targets),
        **timing,
        "cache": cache_stats,
        "log_tail": log_tail,
        "targets": targets,
        "archived_runs": [],
    }


def list_daily_runs(
    reports_root: Path,
    *,
    active_status: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """List all daily evaluation batches under ``reports_root`` plus active live status."""
    root = Path(reports_root).resolve()
    active_bid = (
        str((active_status or {}).get("batch_id") or "")
        if (active_status or {}).get("active")
        else ""
    )
    runs: list[dict[str, Any]] = []
    if root.is_dir():
        for day_dir in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
            if not day_dir.is_dir() or not DATE_DIR_RE.fullmatch(day_dir.name):
                continue
            runs.append(
                _build_batch_summary(
                    day_dir,
                    active_batch_id=active_bid,
                    active_status=active_status,
                )
            )
    return {"runs": runs, "active": dict(active_status) if active_status else None}


def get_daily_run_detail(
    reports_root: Path,
    batch_id: str,
    *,
    active_status: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return detailed status and target list for a single daily batch."""
    if not DATE_DIR_RE.fullmatch(batch_id):
        raise FileNotFoundError("日评批次不存在")
    day_dir = Path(reports_root).resolve() / batch_id
    if not day_dir.is_dir():
        raise FileNotFoundError("日评批次不存在")
    active_bid = (
        str((active_status or {}).get("batch_id") or "")
        if (active_status or {}).get("active")
        else ""
    )
    detail = _build_batch_summary(
        day_dir,
        active_batch_id=active_bid,
        active_status=active_status,
    )
    detail["live"] = dict(active_status) if (active_status and active_bid == batch_id) else None
    return detail
