"""Daily suite triggering, profile suite launch, ref resolution, stop, and batch deletion."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval.common.repo_url import short_repo_label
from mem_eval_workbench.server.config import DEFAULT_SUT_REF, DEFAULT_SUT_REPO
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import (
    daily_index,
    daily_live,
    daily_schedule,
    task_store,
)
from mem_eval_workbench.server.services import system_profiles as sp_svc
from mem_eval_workbench.server.services.profile_store import locate_daily_suite_path

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
RECENT_SOURCES_FILE = ".daily-recent-sources.json"


def _load_recent_sources(reports_root: Path) -> list[dict[str, str]]:
    path = Path(reports_root) / RECENT_SOURCES_FILE
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)][:8]
    except (OSError, ValueError):
        pass
    return []


def _record_recent_source(reports_root: Path, repo_url: str, ref: str) -> None:
    if not repo_url:
        return
    items = _load_recent_sources(reports_root)
    entry = {"repo_url": repo_url, "ref": ref, "repo_label": short_repo_label(repo_url)}
    deduped = [entry] + [
        it for it in items if not (it.get("repo_url") == repo_url and it.get("ref") == ref)
    ]
    atomic_write_json(Path(reports_root) / RECENT_SOURCES_FILE, deduped[:8])


def available_daily_targets(
    kit: Path,
    *,
    task_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Combine SystemProfile routine targets with fallback daily_suite.yml targets."""
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    if task_root is not None:
        for prof in sp_svc.list_system_profiles(task_root, kit=kit, routine_only=True):
            tid = str(prof.get("routine_target_id") or prof["id"])
            if tid in seen:
                continue
            seen.add(tid)
            targets.append(
                {
                    "id": tid,
                    "name": prof["name"],
                    "subject_id": prof["subject_id"],
                    "subject_name": prof["subject_id"],
                    "config_group": prof.get("routine_config_group") or prof["id"],
                    "description": prof.get("description") or prof["name"],
                    "enabled": True,
                    "profile_id": prof["id"],
                }
            )
    if targets:
        return targets
    suite_path = locate_daily_suite_path(kit)
    if suite_path.is_file():
        doc = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
        for item in doc.get("targets") or []:
            tid = str(item.get("id") or "")
            if not tid or tid in seen:
                continue
            seen.add(tid)
            targets.append(
                {
                    "id": tid,
                    "name": str(item.get("description") or tid),
                    "subject_id": str(item.get("subject_id") or ""),
                    "subject_name": str(item.get("subject_name") or item.get("subject_id") or ""),
                    "config_group": str(item.get("config_group") or ""),
                    "description": str(item.get("description") or tid),
                    "enabled": bool(item.get("enabled", True)),
                    "profile_id": "",
                }
            )
    return targets


def get_trigger_defaults(
    reports_root: Path,
    kit: Path,
    *,
    task_root: Path | None = None,
) -> dict[str, Any]:
    """Return trigger UI defaults (targets, presets, recent sources, default ref)."""
    return {
        "available_targets": available_daily_targets(kit, task_root=task_root),
        "sampling_presets": list(daily_schedule.SAMPLING_PRESETS),
        "recent_sources": _load_recent_sources(reports_root),
        "default_repo_url": DEFAULT_SUT_REPO,
        "default_ref": DEFAULT_SUT_REF,
        "default_deadline_at": "08:00",
    }


def resolve_ref_preview(
    bench: Path,
    payload: Mapping[str, Any],
    *,
    allow_local: bool = False,
) -> dict[str, Any]:
    """Validate and resolve a SUT repo + branch/commit/MR reference."""
    repo_url = str(payload.get("repo_url") or DEFAULT_SUT_REPO).strip()
    ref = str(payload.get("ref") or DEFAULT_SUT_REF).strip()
    mr = str(payload.get("mr") or "").strip()
    try:
        from mem_eval_workbench.daily.sut_source import (
            SutResolveOptions,
            normalize_sut_source,
            resolve_sut_source,
        )

        normalized = normalize_sut_source(
            {"mode": "mr" if mr else "branch", "repo_url": repo_url, "ref": ref, "mr": mr},
            allow_local=allow_local,
        )
        return dict(
            resolve_sut_source(
                bench,
                repo_url=str(normalized.get("repo_url") or repo_url),
                ref=str(normalized.get("ref") or ref),
                options=SutResolveOptions(allow_local=allow_local, checkout=False),
            )
        )
    except ImportError:
        if not repo_url.startswith(("https://", "http://")) and not allow_local:
            raise ValueError("仅支持 HTTP(S) 代码仓库地址") from None
        return {
            "repo_url": repo_url,
            "repo_label": short_repo_label(repo_url),
            "ref": ref or mr,
            "mr": mr,
            "commit": "",
            "short_commit": "",
            "resolved": False,
        }


def _allocate_batch_id(reports_root: Path) -> str:
    now = datetime.now(SHANGHAI_TZ)
    base = now.strftime("%Y-%m-%d")
    if not (Path(reports_root) / base).exists():
        return base
    return now.strftime("%Y-%m-%d_%H-%M-%S")


@dataclass(frozen=True)
class DailyRunLaunchContext:
    """Context for starting a daily suite or profile comparison suite batch."""

    bench: Path
    kit: Path
    sut: Path
    triggered_by: str = "console"
    trigger_source: str = "daily_manual"
    credential: str = ""
    is_sweep: bool = False
    deadline_at: str = ""


def start_daily_run(
    reports_root: Path,
    payload: Mapping[str, Any],
    context: DailyRunLaunchContext,
) -> dict[str, Any]:
    """Start an asynchronous daily evaluation suite batch via ``mem-daily run``."""
    root = Path(reports_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    live = daily_live.get_daily_run_status(root)
    if live["active"]:
        raise ConflictError("当前已有每日例行评测正在运行，请等待完成或先停止")
    batch_id = _allocate_batch_id(root)
    batch_dir = root / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    log_path = batch_dir / "daily-trigger.log"
    targets = payload.get("targets") or []
    repo_url = str(payload.get("sut_repo") or DEFAULT_SUT_REPO).strip()
    ref = str(payload.get("sut_ref") or DEFAULT_SUT_REF).strip()
    _record_recent_source(root, repo_url, ref)
    is_official = (
        repo_url == DEFAULT_SUT_REPO
        and ref == DEFAULT_SUT_REF
        and str(payload.get("sampling_preset") or "daily_422") != "smoke_8"
    )
    meta = {
        "batch_id": batch_id,
        "trigger_source": context.trigger_source,
        "triggered_by": context.triggered_by,
        "is_official_main": is_official,
        "targets": list(targets),
        "sampling_preset": str(payload.get("sampling_preset") or "daily_422"),
        "sut_repo": repo_url,
        "sut_ref": ref,
    }
    atomic_write_json(batch_dir / ".console-suite" / "suite.json", meta)
    env = dict(os.environ)
    if context.credential:
        env.setdefault("API_KEY", context.credential)
    cmd = [
        sys.executable,
        "-m",
        "mem_eval_workbench.cli.daily_cli",
        "run",
        "--reports-root",
        str(root),
        "--date",
        batch_id,
        "--bench",
        str(Path(context.bench).resolve()),
        "--sut",
        str(Path(context.sut).resolve()),
    ]
    if targets:
        cmd.extend(["--targets", ",".join(str(t) for t in targets)])
    with log_path.open("ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(Path(context.kit).resolve()),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    state = {
        "status": "running",
        "batch_id": batch_id,
        "pid": proc.pid,
        "started_at": task_store.now_iso(),
        "triggered_by": context.triggered_by,
        "trigger_source": context.trigger_source,
        "deadline_at": str(payload.get("deadline_at") or context.deadline_at),
        "log_path": str(log_path),
    }
    atomic_write_json(root / daily_live.STATE_FILENAME, state)
    return {"started": True, **state}


def launch_profile_suite(
    reports_root: Path,
    system_profiles: list[Mapping[str, Any]],
    context: DailyRunLaunchContext,
) -> dict[str, Any]:
    """Launch a multi-profile comparison or 1D sweep suite batch."""
    target_ids = [str(p["id"]) for p in system_profiles]
    suite_ctx = DailyRunLaunchContext(
        bench=context.bench,
        kit=context.kit,
        sut=context.sut,
        triggered_by=context.triggered_by,
        trigger_source="profile_suite",
        credential=context.credential,
        is_sweep=context.is_sweep,
        deadline_at=context.deadline_at,
    )
    started = start_daily_run(
        reports_root,
        {"targets": target_ids, "deadline_at": context.deadline_at},
        suite_ctx,
    )
    batch_dir = Path(reports_root).resolve() / started["batch_id"]
    meta_path = batch_dir / ".console-suite" / "suite.json"
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["is_official_main"] = False
        meta["is_sweep"] = context.is_sweep
        atomic_write_json(meta_path, meta)
    return started


def stop_daily_run(reports_root: Path) -> dict[str, Any]:
    """Send SIGTERM to an active daily suite process group."""
    root = Path(reports_root).resolve()
    live = daily_live.get_daily_run_status(root)
    if not live["active"]:
        raise ConflictError("当前没有正在运行的每日例行批次")
    pid = live.get("pid")
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
    state_path = root / daily_live.STATE_FILENAME
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["status"] = "stopping"
        state["stop_requested_at"] = task_store.now_iso()
        atomic_write_json(state_path, state)
    return {"stopping": True, "batch_id": live.get("batch_id", "")}


def delete_daily_batch(
    reports_root: Path,
    batch_id: str,
    *,
    confirm_batch_id: str = "",
    on_trend_invalidate: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Delete a completed daily batch directory with official-batch confirmation guard."""
    if not daily_index.DATE_DIR_RE.fullmatch(batch_id):
        raise FileNotFoundError("日评批次不存在")
    root = Path(reports_root).resolve()
    live = daily_live.get_daily_run_status(root)
    if live["active"] and live.get("batch_id") == batch_id:
        raise ConflictError("运行中的日评批次不可删除，请先停止")
    target = (root / batch_id).resolve()
    if not target.is_relative_to(root) or not target.is_dir():
        raise FileNotFoundError("日评批次不存在")
    detail = daily_index.get_daily_run_detail(root, batch_id)
    if detail.get("is_official_main") and confirm_batch_id and confirm_batch_id != batch_id:
        raise ValueError("删除确认批次 ID 不匹配")
    with file_lock(root / daily_live.LOCK_FILENAME):
        shutil.rmtree(target)
    if on_trend_invalidate is not None:
        on_trend_invalidate(root)
    return {"deleted": True, "batch_id": batch_id}
