"""Daily multi-subject evaluation orchestrator, indexer, and report aggregator."""

from __future__ import annotations

import fcntl
import json
import math
import os
import signal
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.storage.profile_yaml import read_snapshot, write_once
from mem_eval_workbench.daily.retention import prune_reports_root
from mem_eval_workbench.daily.runner_deadlines import (
    DeadlineConfig,
    DeadlineWindow,
    ExecutorFn,
    compute_target_deadlines,
    default_subprocess_exec,
    resolve_deadline_at_epoch,
    resolve_suite_deadlines,
)
from mem_eval_workbench.daily.runner_index import (
    allocate_append_only_out_dir,
    build_execution_plan,
    merge_date_index_entries,
    summarize_report_for_index,
    write_daily_index,
)
from mem_eval_workbench.daily.runner_preflight import run_preflight
from mem_eval_workbench.daily.runner_reports import (
    evaluate_post_run_regressions,
    finalize_stale_run_status,
    notify_webhook,
    rebuild_reports_in_date_dir,
    write_suite_trend,
)
from mem_eval_workbench.daily.runner_targets import (
    execute_agent_memory_target,
    execute_competitor_target,
)
from mem_eval_workbench.daily.runtime_config import ensure_readable_dir
from mem_eval_workbench.daily.suite_config import SuiteConfig, TargetConfig
from mem_eval_workbench.reporting.daily_report import generate_report_for_run
from mem_eval_workbench.reporting.summary import generate_daily_summary
from mem_eval_workbench.reporting.trend import build_daily_trend, write_daily_trend


@dataclass(frozen=True)
class DailyRunOptions:
    """Typed options controlling one ``run_daily_suite`` invocation."""

    run_date: str
    reports_root: Path
    target_ids: tuple[str, ...] = ()
    subjects: tuple[str, ...] = ()
    config_groups: tuple[str, ...] = ()
    include_disabled: bool = False
    run_tag: str = ""
    fail_fast: bool = False
    retry_failed: bool = False
    frozen_dir_override: Path | None = None
    max_wall_hours: float | None = None
    deadline_at: str | None = None
    target_max_wall_hours: float | None = None
    timebox_grace_seconds: float | None = None
    keep_backend_data: bool | None = None
    prune_keep_days: int | None = None
    executor: ExecutorFn = default_subprocess_exec


@dataclass
class _SuiteRunState:
    opts: DailyRunOptions
    deadlines: DeadlineWindow
    date_dir: Path
    target_env_fn: Callable[[TargetConfig], dict[str, str]]
    entries: list[dict[str, Any]]
    prepared_frozen: dict[tuple[str, str], Path]
    any_failed: bool = False
    any_time_boxed: bool = False
    interrupted: bool = False


def _env_nonneg_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        return default
    if not math.isfinite(parsed) or parsed < 0:
        return default
    return parsed


def _build_notification_payload(
    *,
    run_date: str,
    suite_status: str,
    entries: list[dict[str, Any]],
    regression_alerts: list[dict[str, Any]],
    paths: dict[str, dict[str, str]],
) -> dict[str, Any]:
    return {
        "event": "daily_evaluation_completed",
        "run_date": run_date,
        "status": suite_status,
        "target_count": len(entries),
        "succeeded_targets": sum(1 for e in entries if e["status"] == "succeeded"),
        "time_boxed_targets": sum(
            1 for e in entries if e["status"] in {"time_boxed", "skipped_time_boxed"}
        ),
        "failed_targets": sum(1 for e in entries if e["status"] == "failed"),
        "regression_alert_count": len(regression_alerts),
        "regression_alerts": regression_alerts,
        "index_md": paths["index"]["markdown_path"],
        "summary_md": paths["summary"]["markdown_path"],
        "summary_html": paths["summary"]["html_path"],
        "trend_md": paths["trend"]["markdown_path"],
        "trend_html": paths["trend"]["html_path"],
        "entries": [
            {
                "target_id": entry["target_id"],
                "status": entry["status"],
                "overall_mean_score_percent": entry.get("overall_mean_score_percent"),
                "llm_total_tokens": entry.get("llm_total_tokens"),
                "llm_cache_hit_rate_percent": entry.get("llm_cache_hit_rate_percent"),
                "embedding_cache_hit_rate_percent": entry.get("embedding_cache_hit_rate_percent"),
            }
            for entry in entries
        ],
    }


def _copy_profile_snapshot_if_present(
    suite: SuiteConfig, target: TargetConfig, out_dir: Path
) -> None:
    snapshot = target.profile_metadata.get("config_snapshot")
    if not snapshot:
        return
    data = read_snapshot(suite.config_path.parent / "snapshots" / target.id, snapshot)
    write_once(out_dir / snapshot["file"], data)


def _run_target_step(
    target: TargetConfig,
    out_dir: Path,
    target_env: dict[str, str],
    *,
    ctx: dict[str, Any],
) -> tuple[int, str | None, bool]:
    rc = 1
    err_msg: str | None = None
    interrupted = False
    active_frozen_dir: Path | None = None
    try:
        if target.subject_type == "agent_memory":
            rc = execute_agent_memory_target(target, out_dir, target_env, ctx=ctx)
        else:
            rc, active_frozen_dir = execute_competitor_target(target, out_dir, target_env, ctx=ctx)
    except KeyboardInterrupt:
        rc = 3
        err_msg = "Interrupted by SIGTERM/SIGINT"
        interrupted = True
        has_meta = (out_dir / "run-spec.json").is_file() or (out_dir / "identity.json").is_file()
        if target.subject_type == "competitor" and has_meta:
            with suppress(Exception):
                generate_report_for_run(
                    out_dir, frozen_dir=active_frozen_dir, subject_type="competitor"
                )
    except Exception as exc:  # noqa: BLE001
        rc = 1
        err_msg = f"{type(exc).__name__}: {exc}"
    return rc, err_msg, interrupted


def _finalize_suite_reports(
    reports_root: Path,
    date_dir: Path,
    *,
    run_date: str,
    entries: list[dict[str, Any]],
    interrupted: bool,
) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    prev_sigterm = None
    with suppress(ValueError, OSError):
        prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    regression_alerts: list[dict[str, Any]] = []
    try:
        _summary_doc, summary_paths = generate_daily_summary(date_dir, run_date=run_date)
        merged_entries = merge_date_index_entries(date_dir, entries)
        index_paths = write_daily_index(date_dir, run_date=run_date, entries=merged_entries)
        trend_paths = write_suite_trend(reports_root)
        if not interrupted:
            drop_threshold = _env_nonneg_float("DAILY_REGRESSION_DROP_THRESHOLD_PCT", 2.0)
            regression_alerts = evaluate_post_run_regressions(
                reports_root, date_dir, entries, max_score_drop_pct=drop_threshold
            )
    finally:
        if prev_sigterm is not None:
            with suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, prev_sigterm)
    return {"index": index_paths, "summary": summary_paths, "trend": trend_paths}, regression_alerts


def _make_target_env_builder() -> Callable[[TargetConfig], dict[str, str]]:
    base_env = os.environ.copy()
    model_envs = json.loads(base_env.pop("MINI8_TARGET_MODEL_KEYS", "{}"))

    def _target_env(target: TargetConfig) -> dict[str, str]:
        child = base_env.copy()
        if model_envs:
            overrides = model_envs[target.profile_metadata["model_profile_id"]]
            if overrides.get("API_KEY"):
                child.pop("MINI8_PROVIDER_KEYS_FILE", None)
                child.pop("MINI8_PROVIDER_KEYS", None)
            child.update(overrides)
        return child

    return _target_env


def _run_single_target_in_suite(
    suite: SuiteConfig,
    target: TargetConfig,
    state: _SuiteRunState,
) -> bool:
    """Execute or skip one target; returns True when the suite loop should stop early."""
    opts = state.opts
    deadlines = state.deadlines
    date_dir = state.date_dir
    target_env_fn = state.target_env_fn
    out_dir = allocate_append_only_out_dir(
        date_dir, target, run_tag=opts.run_tag, retry_failed=opts.retry_failed
    )
    _copy_profile_snapshot_if_present(suite, target, out_dir)
    if deadlines.soft_deadline is not None and time.time() >= deadlines.soft_deadline:
        state.any_time_boxed = True
        state.entries.append(
            summarize_report_for_index(
                out_dir,
                date_dir=date_dir,
                target_id=target.id,
                status="skipped_time_boxed",
                meta={
                    "exit_code": 3,
                    "elapsed_seconds": 0.0,
                    "error": (
                        f"Skipped because suite reached {deadlines.effective_max_hours:.2f}h "
                        "time-box"
                    ),
                },
            )
        )
        merged = merge_date_index_entries(date_dir, state.entries)
        write_daily_index(date_dir, run_date=opts.run_date, entries=merged)
        return False

    started = time.perf_counter()
    soft_dl, hard_dl, limit_s = compute_target_deadlines(deadlines, time.time())
    step_ctx = {
        "suite": suite,
        "date_dir": date_dir,
        "logical_run_date": opts.run_date[:10],
        "run_tag": opts.run_tag,
        "retry_failed": opts.retry_failed,
        "keep_backend_data": opts.keep_backend_data,
        "frozen_override": (
            opts.frozen_dir_override.resolve() if opts.frozen_dir_override else None
        ),
        "prepared_frozen_by_contract": state.prepared_frozen,
        "target_environment": target_env_fn,
        "executor": opts.executor,
        "target_soft_deadline": soft_dl,
        "target_hard_deadline": hard_dl,
        "target_limit_seconds": limit_s,
    }
    rc, err_msg, interrupted = _run_target_step(
        target, out_dir, target_env_fn(target), ctx=step_ctx
    )
    state.interrupted = state.interrupted or interrupted
    elapsed = time.perf_counter() - started
    if rc == 0:
        status = "succeeded"
    elif rc == 3:
        status = "time_boxed"
        state.any_time_boxed = True
    else:
        status = "failed"
        state.any_failed = True
    if state.interrupted or rc != 0:
        finalize_stale_run_status(
            out_dir,
            status="interrupted" if state.interrupted else status,
            elapsed_seconds=elapsed,
            error=err_msg,
        )
    state.entries.append(
        summarize_report_for_index(
            out_dir,
            date_dir=date_dir,
            target_id=target.id,
            status=status,
            meta={"exit_code": rc, "elapsed_seconds": elapsed, "error": err_msg},
        )
    )
    merged = merge_date_index_entries(date_dir, state.entries)
    write_daily_index(date_dir, run_date=opts.run_date, entries=merged)
    return state.interrupted or (rc != 0 and opts.fail_fast)


def run_daily_suite(
    suite: SuiteConfig,
    *,
    options: DailyRunOptions | None = None,
    **kwargs: Any,
) -> tuple[int, dict[str, Any]]:
    """Execute selected daily targets under a global lock and emit summary, index, and trend."""
    opts = options if options is not None else DailyRunOptions(**kwargs)
    targets = suite.select_targets(
        target_ids=opts.target_ids,
        subjects=opts.subjects,
        config_groups=opts.config_groups,
        include_disabled=opts.include_disabled,
    )
    if not targets:
        raise SystemExit("No targets matched selection.")

    reports_root = ensure_readable_dir(Path(opts.reports_root).resolve())
    date_dir = (reports_root / opts.run_date).resolve()
    lock_path = reports_root / ".daily-suite.lock"

    with lock_path.open("a", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit(f"Another daily suite run is already active ({lock_path})") from exc

        ensure_readable_dir(date_dir)
        target_env_fn = _make_target_env_builder()
        deadlines = resolve_suite_deadlines(
            DeadlineConfig(
                suite_timezone=suite.timezone,
                max_wall_hours=opts.max_wall_hours,
                deadline_at=opts.deadline_at,
                target_max_wall_hours=opts.target_max_wall_hours,
                timebox_grace_seconds=opts.timebox_grace_seconds,
            ),
            now_epoch=time.time(),
        )
        state = _SuiteRunState(
            opts=opts,
            deadlines=deadlines,
            date_dir=date_dir,
            target_env_fn=target_env_fn,
            entries=[],
            prepared_frozen={},
        )
        for target in targets:
            if _run_single_target_in_suite(suite, target, state):
                break

        report_paths, regression_alerts = _finalize_suite_reports(
            reports_root,
            date_dir,
            run_date=opts.run_date,
            entries=state.entries,
            interrupted=state.interrupted,
        )
        result_summary: dict[str, Any] = {
            "run_date": opts.run_date,
            "date_dir": str(date_dir),
            "index": report_paths["index"],
            "summary": report_paths["summary"],
            "trend": report_paths["trend"],
            "time_boxed": state.any_time_boxed,
            "max_wall_hours": deadlines.effective_max_hours,
            "regression_alerts": regression_alerts,
            "entries": state.entries,
        }
        webhook_url = os.getenv("DAILY_NOTIFY_WEBHOOK_URL", "").strip()
        if webhook_url:
            suite_status = (
                "failed"
                if state.any_failed
                else ("time_boxed" if state.any_time_boxed else "succeeded")
            )
            result_summary["notification"] = notify_webhook(
                webhook_url,
                payload=_build_notification_payload(
                    run_date=opts.run_date,
                    suite_status=suite_status,
                    entries=state.entries,
                    regression_alerts=regression_alerts,
                    paths=report_paths,
                ),
            )
        final_code = 1 if state.any_failed else (3 if state.any_time_boxed else 0)
        can_prune = (
            not state.interrupted and opts.prune_keep_days is not None and opts.prune_keep_days >= 1
        )
        if can_prune and opts.prune_keep_days is not None:
            try:
                result_summary["retention_prune"] = prune_reports_root(
                    reports_root,
                    keep_days=opts.prune_keep_days,
                    apply=True,
                    as_of=opts.run_date[:10],
                    acquire_lock=False,
                )
            except (Exception, SystemExit) as exc:  # noqa: BLE001
                result_summary["retention_prune"] = {"error": f"{type(exc).__name__}: {exc}"}
        return final_code, result_summary


__all__ = [
    "DailyRunOptions",
    "allocate_append_only_out_dir",
    "build_daily_trend",
    "build_execution_plan",
    "finalize_stale_run_status",
    "notify_webhook",
    "rebuild_reports_in_date_dir",
    "resolve_deadline_at_epoch",
    "run_daily_suite",
    "run_preflight",
    "write_daily_index",
    "write_daily_trend",
    "write_suite_trend",
]
