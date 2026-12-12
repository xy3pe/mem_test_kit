"""Daily suite triggering, profile suite launch, ref resolution, stop, and batch deletion."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from mem_eval.common.atomic_io import atomic_write_json, ensure_readable_dir, file_lock
from mem_eval.common.repo_url import short_repo_label
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.routine_origin import (
    PLAN_IDS,
    SOURCE_MANUAL,
    SOURCE_PROFILE_SUITE,
    SOURCE_ROUTINE,
    TRIGGER_MANUAL,
    TRIGGERS,
)
from mem_eval_workbench.server.config import DEFAULT_SUT_REF, DEFAULT_SUT_REPO
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import (
    daily_index,
    daily_live,
    daily_process,
    routine_plans,
    task_store,
)
from mem_eval_workbench.server.services.daily_suite_builder import (
    ProfileSuiteLaunchSpec,
    available_daily_targets,
    synthesize_profile_suite,
)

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


def get_trigger_defaults(
    reports_root: Path,
    kit: Path,
    *,
    task_root: Path | None = None,
) -> dict[str, Any]:
    """Return trigger UI defaults (targets, presets, recent sources, default ref)."""
    return {
        "available_targets": available_daily_targets(kit, task_root=task_root),
        "sampling_presets": routine_plans.all_sampling_presets(),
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
    if not isinstance(payload, Mapping):
        raise ValueError("请求体必须是对象")
    raw_repo = str(payload.get("repo_url") or payload.get("sut_repo") or "").strip()
    raw_ref = str(
        payload.get("ref") or payload.get("sut_ref") or payload.get("sut_branch") or ""
    ).strip()
    raw_mr = str(payload.get("mr") or payload.get("sut_mr") or "").strip()
    effective_ref = (f"pr/{raw_mr}" if raw_mr.isdigit() else raw_mr) if raw_mr else raw_ref
    if not effective_ref and not raw_repo:
        effective_ref = DEFAULT_SUT_REF
    effective_repo = raw_repo or (
        "" if effective_ref.startswith(("http://", "https://")) else DEFAULT_SUT_REPO
    )
    from mem_eval_workbench.daily.sut_source import (
        SutResolveOptions,
        normalize_sut_source,
        resolve_sut_source,
    )

    normalized = normalize_sut_source(
        {"repo_url": effective_repo, "ref": effective_ref},
        allow_local=allow_local,
    )
    return dict(
        resolve_sut_source(
            bench,
            repo_url=str(normalized.get("repo_url") or effective_repo),
            ref=str(normalized.get("ref") or effective_ref),
            options=SutResolveOptions(
                allow_local=allow_local,
                materialize=False,
                fast_ls_remote=True,
            ),
        )
    )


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
    trigger_source: str = SOURCE_MANUAL
    routine_plan: str = ""
    trigger: str = TRIGGER_MANUAL
    credential: str = ""
    is_sweep: bool = False
    deadline_at: str = ""
    task_root: Path | None = None
    suite_config: Path | None = None
    extra_env: Mapping[str, str] | None = None
    batch_id: str = ""
    allow_local_sut: bool = False


def _extract_sut_fields(payload: Mapping[str, Any]) -> tuple[str, str, str]:
    src = payload["sut_source"] if isinstance(payload.get("sut_source"), Mapping) else {}
    repo = str(payload.get("sut_repo") or src.get("repo_url") or DEFAULT_SUT_REPO).strip()
    ref = str(payload.get("sut_ref") or src.get("ref") or DEFAULT_SUT_REF).strip()
    mr = str(payload.get("sut_mr") or src.get("mr") or "").strip()
    return repo, ref, mr


def start_daily_run(
    reports_root: Path,
    payload: Mapping[str, Any],
    context: DailyRunLaunchContext,
) -> dict[str, Any]:
    """Start an asynchronous daily evaluation suite batch via ``mem-daily run``."""
    root = ensure_readable_dir(Path(reports_root).resolve())
    with file_lock(root / ".daily-launch.lock"):
        batch_dir = _reserve_batch(root, context)
        return _spawn_batch(batch_dir, payload, context)


def _reserve_batch(root: Path, context: DailyRunLaunchContext) -> Path:
    if daily_live.get_daily_run_status(root)["active"]:
        raise ConflictError("当前已有评测批次正在运行，请等待完成或先停止")
    batch_id = context.batch_id or _allocate_batch_id(root)
    if not daily_index.DATE_DIR_RE.fullmatch(batch_id):
        raise ValueError("无效的评测批次 ID")
    batch_dir = root / batch_id
    if batch_dir.exists() or batch_dir.is_symlink():
        raise ConflictError("评测批次目录已存在，请稍后重试")
    return ensure_readable_dir(batch_dir)


def _spawn_batch(
    batch_dir: Path, payload: Mapping[str, Any], context: DailyRunLaunchContext
) -> dict[str, Any]:
    root, batch_id = batch_dir.parent, batch_dir.name
    log_path = batch_dir / "daily-trigger.log"
    targets = list(payload.get("targets") or [])
    repo_url, ref, sut_mr = _extract_sut_fields(payload)
    _record_recent_source(root, repo_url, f"PR#{sut_mr}" if sut_mr else ref)
    sampling_preset = str(payload.get("sampling_preset") or "daily_1152")
    deadline_at = str(payload.get("deadline_at") or context.deadline_at or "").strip()
    routine_plan = context.routine_plan if context.routine_plan in PLAN_IDS else ""
    trigger = context.trigger if context.trigger in TRIGGERS else TRIGGER_MANUAL
    trigger_source = SOURCE_ROUTINE if routine_plan else context.trigger_source
    is_official = (
        trigger_source != SOURCE_PROFILE_SUITE
        and payload.get("is_official_main") is not False
        and repo_url == DEFAULT_SUT_REPO
        and ref == DEFAULT_SUT_REF
        and not sut_mr
        and sampling_preset in {"daily_1152", "daily_862", "daily_422"}
    )
    started_at = task_store.now_iso()
    sut_info = {
        "repo_url": repo_url,
        "repo_label": short_repo_label(repo_url),
        "ref": f"PR#{sut_mr}" if sut_mr else ref,
        "sut_mr": sut_mr,
        "commit": "",
        "short_commit": "",
    }
    origin = {"trigger_source": trigger_source, "routine_plan": routine_plan, "trigger": trigger}
    common = {
        "batch_id": batch_id,
        **origin,
        "triggered_by": context.triggered_by,
        "is_official_main": is_official,
        "is_sweep": bool(payload.get("is_sweep", context.is_sweep)),
        "sampling_preset": sampling_preset,
        "deadline_at": deadline_at,
        "started_at": started_at,
        "sut_source": sut_info,
    }
    meta = {
        **common,
        "targets": targets,
        "sut_repo": repo_url,
        "sut_ref": ref,
        "sut_mr": sut_mr,
    }
    suite_meta_dir = ensure_readable_dir(batch_dir / ".console-suite")
    atomic_write_json(suite_meta_dir / "suite.json", meta, mode=0o644)
    env = daily_process.build_daily_spawn_env(context, root, deadline_at=deadline_at)
    if "update_competitors" in payload:
        env["DAILY_UPDATE_COMPETITORS"] = str(bool(payload["update_competitors"])).lower()
    cmd = daily_process.build_daily_cli_cmd(
        root=root,
        batch_id=batch_id,
        context=context,
        payload=payload,
        sut_fields=(repo_url, ref, sut_mr),
    )
    state_path = root / daily_live.STATE_FILENAME
    reservation = {
        **common,
        "status": "starting",
        "instance_id": uuid4().hex,
        "log_path": str(log_path),
    }
    with log_path.open("ab") as log_fh:
        atomic_write_json(state_path, reservation)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(Path(context.kit).resolve()),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            atomic_write_json(state_path, {**reservation, "status": "failed"})
            raise
    state = {
        **reservation,
        "status": "running",
        "pid": proc.pid,
        "pid_start": task_store.process_stamp(proc.pid),
    }
    # Recover the PID even if replacing the public launch projection fails.
    try:
        atomic_write_json(root / ".daily-spawn.json", state)
    except OSError:
        logging.getLogger(__name__).warning("Cannot save launch receipt", exc_info=True)
    atomic_write_json(state_path, state)
    return {"started": True, **state}


def launch_profile_suite(
    reports_root: Path,
    system_profiles: list[Mapping[str, Any]],
    context: DailyRunLaunchContext,
    *,
    spec: ProfileSuiteLaunchSpec | None = None,
) -> dict[str, Any]:
    """Launch a multi-profile comparison or 1D sweep suite batch with synthesized suite.yml."""
    root = ensure_readable_dir(Path(reports_root).resolve())
    launch_spec = spec or ProfileSuiteLaunchSpec(allow_local_sut=context.allow_local_sut)
    with file_lock(root / ".daily-launch.lock"):
        batch_dir = _reserve_batch(root, context)
        return _spawn_profiles(batch_dir, system_profiles, context, launch_spec)


def _spawn_profiles(
    batch_dir: Path,
    system_profiles: list[Mapping[str, Any]],
    context: DailyRunLaunchContext,
    launch_spec: ProfileSuiteLaunchSpec,
) -> dict[str, Any]:
    try:
        suite_yml, target_ids, extra_env, sample_preset = synthesize_profile_suite(
            batch_dir,
            system_profiles,
            context=context,
            spec=launch_spec,
        )
    except Exception:
        # Only configuration generation is known to be strictly before spawn.
        shutil.rmtree(batch_dir, ignore_errors=True)
        raise
    merged_env = {**(context.extra_env or {}), **extra_env}
    suite_ctx = DailyRunLaunchContext(
        bench=context.bench,
        kit=context.kit,
        sut=context.sut,
        triggered_by=context.triggered_by,
        trigger_source=SOURCE_PROFILE_SUITE,
        credential=merged_env.get("API_KEY") or context.credential,
        is_sweep=context.is_sweep,
        deadline_at=context.deadline_at,
        task_root=context.task_root,
        suite_config=suite_yml,
        extra_env=merged_env,
        batch_id=batch_dir.name,
        allow_local_sut=launch_spec.allow_local_sut or context.allow_local_sut,
    )
    return _spawn_batch(
        batch_dir,
        {
            "targets": target_ids,
            "deadline_at": context.deadline_at,
            "sampling_preset": sample_preset,
            "sut_source": launch_spec.sut_source_cfg or {},
            "is_official_main": False,
            "is_sweep": context.is_sweep,
            "update_kit": False,
        },
        suite_ctx,
    )


def stop_daily_run(
    reports_root: Path, batch_id: str, *, instance_id: str | None = None
) -> dict[str, Any]:
    """Apply a stop to the observed instance only, serialized with launch and removal."""
    root = Path(reports_root).resolve()
    with file_lock(root / ".daily-launch.lock"):
        live = daily_live.get_daily_run_status(root)
        stale = instance_id is not None and instance_id != live["instance_id"]
        if not batch_id or live["batch_id"] != batch_id or stale:
            raise ConflictError("评测批次已变更，请刷新后再试")
        result = {"stopping": True, "batch_id": batch_id}
        if live["status"] == "stopping":
            return result
        if not live["can_stop"]:
            raise ConflictError("当前批次不处于可停止状态")
        path = root / daily_live.STATE_FILENAME
        state = task_store.read_json(path)
        if state.get("status") == "starting":
            state = task_store.read_json(root / ".daily-spawn.json")
        if not task_store.process_matches(state):
            raise ConflictError("评测进程已退出或变更")
        try:
            os.killpg(state["pid"], signal.SIGTERM)
        except OSError as exc:
            raise ConflictError("未能停止评测进程，请刷新状态") from exc
        atomic_write_json(
            path, {**state, "status": "stopping", "stop_requested_at": task_store.now_iso()}
        )
        return result


def _cleanup_batch_mirror_tasks(task_root: Path | None, batch_id: str) -> list[str]:
    """Delete console-tasks mirror directories belonging to a deleted daily batch."""
    if task_root is None:
        return []
    root = Path(task_root).resolve()
    if not root.is_dir():
        return []
    removed: list[str] = []
    for tfile in sorted(root.glob("*/task.json")):
        folder = tfile.parent
        if (
            folder.is_symlink()
            or tfile.is_symlink()
            or not task_store.TASK_ID_RE.fullmatch(folder.name)
        ):
            continue
        try:
            doc = json.loads(tfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        if str(doc.get("daily_batch_id") or "").strip() != batch_id:
            continue
        if doc.get("id", folder.name) != folder.name:
            continue
        try:
            shutil.rmtree(folder)
        except OSError:
            logging.getLogger(__name__).warning(
                "Cannot remove mirror %s", folder.name, exc_info=True
            )
        else:
            removed.append(folder.name)
    return removed


def delete_daily_batch(
    reports_root: Path,
    batch_id: str,
    *,
    confirm_batch_id: str = "",
    task_root: Path | None = None,
    on_trend_invalidate: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Delete a completed daily batch directory with official-batch confirmation guard."""
    if not daily_index.DATE_DIR_RE.fullmatch(batch_id):
        raise FileNotFoundError("日评批次不存在")
    root = Path(reports_root).resolve()
    with file_lock(root / ".daily-launch.lock"):
        live = daily_live.get_daily_run_status(root)
        uncertain = not live["batch_id"] or live["phase"] == "unknown"
        if live["active"] and (live["batch_id"] == batch_id or uncertain):
            raise ConflictError("批次正在运行或清理中，暂不可删除")
        target = root / batch_id
        if target.is_symlink() or not target.is_dir():
            raise FileNotFoundError("日评批次不存在")
        detail = daily_index.get_daily_run_detail(root, batch_id)
        if detail.get("is_official_main") and confirm_batch_id != batch_id:
            raise ValueError("删除确认批次 ID 不匹配")
        if any(task_store.is_file_locked_ro(path) for path in target.glob("*/.daily-run.lock")):
            raise ConflictError("批次仍有评测目标在运行")
        with file_lock(root / daily_live.LOCK_FILENAME):
            shutil.rmtree(target)
        deleted_mirror_tasks = _cleanup_batch_mirror_tasks(task_root, batch_id)
    if on_trend_invalidate is not None:
        on_trend_invalidate(root)
    return {
        "deleted": True,
        "batch_id": batch_id,
        "deleted_mirror_tasks": deleted_mirror_tasks,
    }


__all__ = [
    "DailyRunLaunchContext",
    "ProfileSuiteLaunchSpec",
    "delete_daily_batch",
    "get_trigger_defaults",
    "launch_profile_suite",
    "resolve_ref_preview",
    "start_daily_run",
    "stop_daily_run",
]
