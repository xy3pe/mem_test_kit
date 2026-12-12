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

import yaml

from mem_eval.common.atomic_io import atomic_write_json, file_lock
from mem_eval.common.repo_url import short_repo_label
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.runtime_config import (
    ensure_readable_dir,
    load_bench_local_env,
    merge_local_env_defaults,
)
from mem_eval_workbench.server.config import DEFAULT_SUT_REF, DEFAULT_SUT_REPO
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import (
    daily_index,
    daily_live,
    daily_schedule,
    ops_service,
    task_store,
)
from mem_eval_workbench.server.services import system_profiles as sp_svc
from mem_eval_workbench.server.services.daily_suite_builder import (
    ProfileSuiteLaunchSpec,
    synthesize_profile_suite,
)
from mem_eval_workbench.server.services.profile_store import (
    load_local_env_values,
    locate_daily_suite_path,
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
    trigger_source: str = "daily_manual"
    credential: str = ""
    is_sweep: bool = False
    deadline_at: str = ""
    task_root: Path | None = None
    suite_config: Path | None = None
    extra_env: Mapping[str, str] | None = None
    batch_id: str = ""
    allow_local_sut: bool = False


def _extract_sut_fields(payload: Mapping[str, Any]) -> tuple[str, str, str]:
    src = payload.get("sut_source") if isinstance(payload.get("sut_source"), Mapping) else {}
    repo = str(payload.get("sut_repo") or src.get("repo_url") or DEFAULT_SUT_REPO).strip()
    ref = str(payload.get("sut_ref") or src.get("ref") or DEFAULT_SUT_REF).strip()
    mr = str(payload.get("sut_mr") or src.get("mr") or "").strip()
    return repo, ref, mr


def _resolve_alert_root(context: DailyRunLaunchContext, reports_root: Path) -> Path | None:
    if context.task_root is not None:
        return context.task_root
    bench_path = Path(context.bench).resolve()
    candidates = (
        bench_path / "console-tasks",
        bench_path / "tasks",
        reports_root.parent / "console-tasks",
        reports_root.parent / "tasks",
        bench_path.parent / "console-tasks",
        bench_path.parent / "tasks",
    )
    for cand in candidates:
        if (cand / ops_service.ALERT_POLICY_FILE).is_file():
            return cand
    return None


def _build_daily_cli_cmd(
    *,
    root: Path,
    batch_id: str,
    context: DailyRunLaunchContext,
    payload: Mapping[str, Any],
    sut_fields: tuple[str, str, str],
) -> list[str]:
    repo_url, ref, sut_mr = sut_fields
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
    suite_cfg = context.suite_config or payload.get("suite_config")
    if suite_cfg:
        cmd.extend(["--suite-config", str(Path(suite_cfg).resolve())])
    targets = payload.get("targets") or []
    if targets:
        cmd.extend(["--targets", ",".join(str(t) for t in targets)])
    deadline_at = str(payload.get("deadline_at") or context.deadline_at or "").strip()
    if deadline_at:
        cmd.extend(["--deadline-at", deadline_at])
    preset = str(payload.get("sampling_preset") or "").strip()
    if preset and preset not in {"from_config", "custom", "targeted"} and not suite_cfg:
        cmd.extend(["--sampling-preset", preset])
    if repo_url:
        cmd.extend(["--sut-repo", repo_url])
    if sut_mr:
        cmd.extend(["--sut-mr", sut_mr])
    elif ref:
        cmd.extend(["--sut-ref", ref])
    if payload.get("update_kit") is False or context.trigger_source == "profile_suite":
        cmd.append("--no-auto-update")
    if context.allow_local_sut:
        cmd.append("--allow-local-sut")
    return cmd


def _build_daily_spawn_env(
    context: DailyRunLaunchContext,
    reports_root: Path,
    *,
    deadline_at: str | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    alert_root = _resolve_alert_root(context, reports_root)
    env.update(ops_service.alert_env_overrides(alert_root))
    if context.credential:
        env.setdefault("API_KEY", context.credential)
        env.setdefault("MINI8_PROVIDER_KEY", context.credential)
        env.setdefault("JUDGE_API_KEY", context.credential)
    disable_pool = bool((context.extra_env or {}).get("MINI8_DISABLE_KEY_POOL") == "1")
    if context.extra_env:
        if disable_pool and context.extra_env.get("API_KEY"):
            env.pop("MINI8_PROVIDER_KEYS", None)
            env.pop("MINI8_PROVIDER_KEYS_FILE", None)
        env.update(context.extra_env)
    if deadline_at == "":
        env["DAILY_DEADLINE_AT"] = ""
    bench_local = load_bench_local_env(context.bench, base_env=env)
    env.update(merge_local_env_defaults(env, bench_local))
    if not disable_pool:
        env.pop("MINI8_DISABLE_KEY_POOL", None)
        local_vals = load_local_env_values(kit=context.kit, bench=context.bench, base_env=env)
        for key_var in ("MINI8_PROVIDER_KEYS_FILE", "MINI8_PROVIDER_KEYS"):
            if not env.get(key_var) and local_vals.get(key_var):
                env[key_var] = local_vals[key_var]
    if context.allow_local_sut:
        env["MINI8_ALLOW_LOCAL_SUT"] = "1"
    return env


def start_daily_run(
    reports_root: Path,
    payload: Mapping[str, Any],
    context: DailyRunLaunchContext,
) -> dict[str, Any]:
    """Start an asynchronous daily evaluation suite batch via ``mem-daily run``."""
    root = ensure_readable_dir(Path(reports_root).resolve())
    live = daily_live.get_daily_run_status(root)
    if live["active"]:
        raise ConflictError("当前已有每日例行评测正在运行，请等待完成或先停止")
    batch_id = context.batch_id or _allocate_batch_id(root)
    batch_dir = ensure_readable_dir(root / batch_id)
    log_path = batch_dir / "daily-trigger.log"
    targets = list(payload.get("targets") or [])
    repo_url, ref, sut_mr = _extract_sut_fields(payload)
    _record_recent_source(root, repo_url, f"PR#{sut_mr}" if sut_mr else ref)
    sampling_preset = str(payload.get("sampling_preset") or "daily_1152")
    deadline_at = str(payload.get("deadline_at") or context.deadline_at or "").strip()
    is_official = (
        context.trigger_source != "profile_suite"
        and payload.get("is_official_main") is not False
        and repo_url == DEFAULT_SUT_REPO
        and ref == DEFAULT_SUT_REF
        and not sut_mr
        and sampling_preset not in {"smoke_8", "targeted", "custom"}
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
    meta = {
        "batch_id": batch_id,
        "trigger_source": context.trigger_source,
        "triggered_by": context.triggered_by,
        "is_official_main": is_official,
        "is_sweep": bool(payload.get("is_sweep", context.is_sweep)),
        "targets": targets,
        "sampling_preset": sampling_preset,
        "deadline_at": deadline_at,
        "started_at": started_at,
        "sut_repo": repo_url,
        "sut_ref": ref,
        "sut_mr": sut_mr,
        "sut_source": sut_info,
    }
    suite_meta_dir = ensure_readable_dir(batch_dir / ".console-suite")
    atomic_write_json(suite_meta_dir / "suite.json", meta, mode=0o644)
    env = _build_daily_spawn_env(context, root, deadline_at=deadline_at)
    cmd = _build_daily_cli_cmd(
        root=root,
        batch_id=batch_id,
        context=context,
        payload=payload,
        sut_fields=(repo_url, ref, sut_mr),
    )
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
        "started_at": started_at,
        "triggered_by": context.triggered_by,
        "trigger_source": context.trigger_source,
        "deadline_at": deadline_at,
        "is_official_main": is_official,
        "is_sweep": meta["is_sweep"],
        "sampling_preset": sampling_preset,
        "sut_source": sut_info,
        "log_path": str(log_path),
    }
    atomic_write_json(root / daily_live.STATE_FILENAME, state)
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
    live = daily_live.get_daily_run_status(root)
    if live["active"]:
        raise ConflictError("当前已有每日例行评测正在运行，请等待完成或先停止")

    launch_spec = spec or ProfileSuiteLaunchSpec(allow_local_sut=context.allow_local_sut)
    batch_id = context.batch_id or _allocate_batch_id(root)
    batch_dir = ensure_readable_dir(root / batch_id)
    try:
        suite_yml, target_ids, extra_env, sample_preset = synthesize_profile_suite(
            batch_dir,
            system_profiles,
            context=context,
            spec=launch_spec,
        )
        merged_env = {**(context.extra_env or {}), **extra_env}
        suite_ctx = DailyRunLaunchContext(
            bench=context.bench,
            kit=context.kit,
            sut=context.sut,
            triggered_by=context.triggered_by,
            trigger_source="profile_suite",
            credential=merged_env.get("API_KEY") or context.credential,
            is_sweep=context.is_sweep,
            deadline_at=context.deadline_at,
            task_root=context.task_root,
            suite_config=suite_yml,
            extra_env=merged_env,
            batch_id=batch_id,
            allow_local_sut=launch_spec.allow_local_sut or context.allow_local_sut,
        )
        return start_daily_run(
            root,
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
    except Exception:
        shutil.rmtree(batch_dir, ignore_errors=True)
        raise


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


def _cleanup_batch_mirror_tasks(task_root: Path | None, batch_id: str) -> list[str]:
    """Delete console-tasks mirror directories belonging to a deleted daily batch."""
    if task_root is None:
        return []
    root = Path(task_root).resolve()
    if not root.is_dir():
        return []
    removed: list[str] = []
    for tfile in sorted(root.glob("*/task.json")):
        try:
            doc = json.loads(tfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        if str(doc.get("daily_batch_id") or "").strip() != batch_id:
            continue
        folder = tfile.parent.resolve()
        if folder.is_relative_to(root) and folder != root:
            shutil.rmtree(folder, ignore_errors=True)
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
    live = daily_live.get_daily_run_status(root)
    if live["active"] and live.get("batch_id") == batch_id:
        raise ConflictError("运行中的日评批次不可删除，请先停止")
    target = (root / batch_id).resolve()
    if not target.is_relative_to(root) or not target.is_dir():
        raise FileNotFoundError("日评批次不存在")
    detail = daily_index.get_daily_run_detail(root, batch_id)
    if detail.get("is_official_main") and confirm_batch_id != batch_id:
        raise ValueError("删除确认批次 ID 不匹配")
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
    "available_daily_targets",
    "delete_daily_batch",
    "get_trigger_defaults",
    "launch_profile_suite",
    "resolve_ref_preview",
    "start_daily_run",
    "stop_daily_run",
]
