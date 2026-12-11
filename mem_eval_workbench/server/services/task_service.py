"""Task lifecycle service: CRUD, inspection, start/stop, profile launch, and artifacts."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from mem_eval_workbench.server.config import default_kit_root
from mem_eval_workbench.server.errors import ConflictError
from mem_eval_workbench.server.services import daily_live
from mem_eval_workbench.server.services import environment_service as environments
from mem_eval_workbench.server.services import model_profiles as mp_svc
from mem_eval_workbench.server.services import sampling_service as sampling
from mem_eval_workbench.server.services import system_profiles as sp_svc
from mem_eval_workbench.server.services import task_config as tcfg
from mem_eval_workbench.server.services import task_store as store
from mem_eval_workbench.server.services.profile_store import normalize_slug

config_from_json = tcfg.config_from_json
default_task_config = tcfg.default_task_config
default_workers = tcfg.default_workers
defaults = tcfg.defaults
subject_catalog = tcfg.subject_catalog
validate_memory_config = tcfg.validate_memory_config


@dataclass(frozen=True)
class TaskCreateOptions:
    """Contextual options for creating a task draft."""

    bench: Path | None = None
    created_by: str = ""
    allow_local_sut: bool = False
    kit: Path | None = None


@dataclass(frozen=True)
class TaskStartOptions:
    """Runtime execution context for starting a task worker."""

    bench: Path
    sut: Path
    revision: str
    config: Mapping[str, Any]
    key: str = ""
    service_keys: Mapping[str, str] = field(default_factory=dict)
    max_concurrent: int = 0
    kit: Path | None = None
    allow_local_sut: bool = False
    explicit_api_key_override: bool = False


_DEFAULT_PROVIDER_KEY_ENVS = frozenset({"", "API_KEY", "MINI8_PROVIDER_KEY"})


def _uses_custom_api_key_env(model_profile: Mapping[str, Any] | None) -> bool:
    if not isinstance(model_profile, Mapping):
        return False
    roles = model_profile.get("roles")
    if not isinstance(roles, Mapping):
        return False
    main = roles.get("memory_llm") or roles.get("construction_llm")
    if not isinstance(main, Mapping):
        return False
    env_name = str(main.get("api_key_env") or "").strip()
    return env_name not in _DEFAULT_PROVIDER_KEY_ENVS


def service_key_env_overrides(
    key: str = "",
    service_keys: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Map workbench credential and service_keys fields to real evaluation env vars."""
    keys = dict(service_keys or {})
    api_key = str(keys.get("api_key") or key or "").strip()
    qa_key = str(keys.get("qa_api_key") or api_key).strip()
    judge_key = str(keys.get("judge_api_key") or api_key).strip()
    embed_key = str(keys.get("embedding_api_key") or keys.get("embedding") or "").strip()
    rerank_key = str(keys.get("reranker_api_key") or keys.get("reranker") or "").strip()
    overrides: dict[str, str] = {}
    if api_key:
        overrides["API_KEY"] = api_key
        overrides["MINI8_PROVIDER_KEY"] = api_key
    if qa_key:
        overrides["QA_API_KEY"] = qa_key
    if judge_key:
        overrides["JUDGE_API_KEY"] = judge_key
    if embed_key:
        overrides["EMBED_API_KEY"] = embed_key
    if rerank_key:
        overrides["MINI8_RERANK_KEY"] = rerank_key
    return overrides


@dataclass(frozen=True)
class ProfileLaunchOptions:
    """4-dimension launch context for ``launch_from_profile``."""

    bench: Path
    sut: Path
    revision: str
    system_profile: Mapping[str, Any]
    model_profile: Mapping[str, Any]
    sample: Any
    sut_source_cfg: Mapping[str, Any] | None = None
    runtime: Mapping[str, Any] | None = None
    service_keys: Mapping[str, str] | None = None
    credential: str = ""
    created_by: str = ""
    max_concurrent: int = 0
    allow_local_sut: bool = False
    name_override: str = ""
    kit: Path | None = None


def create_task(
    root: Path,
    payload: Mapping[str, Any],
    options: TaskCreateOptions | None = None,
) -> dict[str, Any]:
    """Create and persist a new draft task folder under ``root``."""
    opts = options or TaskCreateOptions()
    raw = dict(payload)
    daily_routine = bool(raw.pop("daily_routine", False))
    routine_tid = str(raw.pop("routine_target_id", "") or "").strip()
    routine_group = str(raw.pop("routine_config_group", "") or "").strip()
    cfg = tcfg.config_from_json(
        raw,
        opts.bench,
        allow_local_sut=opts.allow_local_sut,
        kit=opts.kit,
    )
    tid = uuid4().hex
    folder = Path(root) / tid
    folder.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "id": tid,
        "created": store.now_iso(),
        "created_by": opts.created_by,
        "status": "draft",
        "planned": sampling.sample_count(cfg["sample"], kit=opts.kit),
        "completed": 0,
        "config": cfg,
        "daily_routine": daily_routine,
        "routine_config_group": normalize_slug(routine_group or cfg["name"], f"r_{tid[:8]}")
        if daily_routine
        else "",
        "routine_target_id": routine_tid,
        "has_report": False,
    }
    store.write_json(folder / "task.json", doc)
    return doc


def save_task(
    folder: Path,
    payload: Mapping[str, Any],
    bench: Path | None = None,
    *,
    allow_local_sut: bool = False,
    kit: Path | None = None,
) -> dict[str, Any]:
    """Update a draft task's configuration."""
    raw = dict(payload)
    routine_flag = raw.pop("daily_routine", None)
    with store.lock_task(folder):
        task = store.read_task(folder)
        if task.get("status") != "draft":
            raise ConflictError("已启动或已完成的任务不可编辑")
        cfg = tcfg.config_from_json(raw, bench, allow_local_sut=allow_local_sut, kit=kit)
        task["config"] = cfg
        task["planned"] = sampling.sample_count(cfg["sample"], kit=kit)
        if isinstance(routine_flag, bool):
            task["daily_routine"] = routine_flag
        store.write_json(Path(folder) / "task.json", task)
        return task


@lru_cache(maxsize=512)
def _cached_report_summary(
    report_str: str,
    mtime_ns: int,
    size: int,
) -> tuple[Any, Any, Any] | None:
    del mtime_ns, size
    try:
        report = store.read_json(Path(report_str))
    except (OSError, ValueError):
        return None
    sec3 = report.get("3_question_results_and_accuracy") or {}
    acc = sec3.get("overall_accuracy") if isinstance(sec3, Mapping) else {}
    if not isinstance(acc, Mapping):
        return None
    return (
        acc.get("overall_mean_score_percent"),
        acc.get("planned_questions"),
        acc.get("succeeded_questions"),
    )


def inspect_task(folder: Path, *, reports_root: Path | None = None) -> dict[str, Any]:
    """Read and reconcile live task status, progress, and report score."""
    del reports_root
    task = store.read_task(folder)
    report_path = Path(folder) / "run" / "daily_eval_report.json"
    try:
        st = report_path.stat()
    except OSError:
        st = None
    if st is not None:
        task["has_report"] = True
        summary = _cached_report_summary(str(report_path.resolve()), st.st_mtime_ns, st.st_size)
        if summary is not None:
            score, planned, completed = summary
            task["score"] = score
            if planned is not None:
                task["planned"] = planned
            if completed is not None:
                task["completed"] = completed
    if task.get("status") in {"running", "queued", "stopping"}:
        jobs = daily_live.read_job_progress(Path(folder) / "run")
        if jobs:
            task["jobs"] = jobs
            qe = jobs.get("query_eval")
            if isinstance(qe, Mapping) and qe.get("succeeded") is not None:
                task["completed"] = int(qe["succeeded"])
    if task.get("status") in {"running", "queued"}:
        lock_file = Path(folder) / "task.lock"
        alive = store.pid_alive(task.get("pid")) or store.is_file_locked_ro(lock_file)
        if not alive:
            task["status"] = "succeeded" if task.get("has_report") else "failed"
            task.setdefault("ended", store.now_iso())
            with contextlib.suppress(OSError):
                store.write_json(Path(folder) / "task.json", task)
    return task


def stop_task(folder: Path) -> dict[str, Any]:
    """Send SIGTERM to a running task worker and mark stopping."""
    task = store.read_task(folder)
    if task.get("status") not in {"running", "queued"}:
        raise ConflictError("当前任务未处于运行状态")
    pid = task.get("pid")
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
    task["status"] = "stopping"
    task["stop_requested_at"] = store.now_iso()
    store.write_json(Path(folder) / "task.json", task)
    return task


def start_task(folder: Path, options: TaskStartOptions) -> dict[str, Any]:
    """Start a task worker subprocess for ``folder``."""
    root = Path(folder).parent
    limit = options.max_concurrent
    if limit > 0 and store.active_running_count(root, exclude_id=folder.name) >= limit:
        raise ConflictError(f"当前运行任务数已达上限（{limit}），请稍后再试")
    store.check_external_port_conflicts(root, options.config, exclude_id=folder.name)
    with store.lock_task(folder):
        task = store.read_task(folder)
        if task.get("status") != "draft":
            raise ConflictError("该任务已经启动或结束")
        task["config"] = dict(options.config)
        task["status"] = "queued"
        task["started"] = store.now_iso()
        task["sut_revision"] = options.revision
        task["planned"] = sampling.sample_count(options.config["sample"], kit=options.kit)
        store.write_json(Path(folder) / "task.json", task)
    env = dict(os.environ)
    key_overrides = service_key_env_overrides(options.key, options.service_keys)
    if options.explicit_api_key_override and key_overrides.get("API_KEY"):
        env.pop("MINI8_PROVIDER_KEYS", None)
        env.pop("MINI8_PROVIDER_KEYS_FILE", None)
        env["MINI8_DISABLE_KEY_POOL"] = "1"
    else:
        env.pop("MINI8_DISABLE_KEY_POOL", None)
    env.update(key_overrides)
    if options.allow_local_sut:
        env["MINI8_ALLOW_LOCAL_SUT"] = "1"
    cmd = [
        sys.executable,
        "-m",
        "mem_eval_workbench.cli.workbench_cli",
        "worker",
        "--task-dir",
        str(Path(folder).resolve()),
        "--bench",
        str(Path(options.bench).resolve()),
        "--sut",
        str(Path(options.sut).resolve()),
    ]
    log_path = Path(folder) / "execution.log"
    with log_path.open("ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    task["pid"] = proc.pid
    task["status"] = "running"
    store.write_json(Path(folder) / "task.json", task)
    return task


def launch_from_profile(root: Path, options: ProfileLaunchOptions) -> dict[str, Any]:
    """Assemble a task from SystemProfile + ModelProfile + sample + runtime and launch it."""
    assembled = sp_svc.assemble_task_config(
        options.system_profile,
        options.model_profile,
        options.sample,
        sp_svc.TaskAssemblyOptions(
            runtime=options.runtime,
            sut_source_cfg=options.sut_source_cfg,
            bench=options.bench,
            name_override=options.name_override,
        ),
    )
    created = create_task(
        root,
        assembled,
        TaskCreateOptions(
            bench=options.bench,
            created_by=options.created_by,
            allow_local_sut=options.allow_local_sut,
            kit=options.kit,
        ),
    )
    folder = Path(root) / created["id"]
    task = store.read_task(folder)
    task["profile_metadata"] = sp_svc.profile_metadata_for_target(
        options.system_profile,
        options.model_profile,
    )
    task["model_profile"] = deepcopy(dict(options.model_profile))
    store.write_json(folder / "task.json", task)
    creds = mp_svc.resolve_model_profile_credentials_with_local_env(
        options.model_profile,
        kit=options.kit or default_kit_root(),
        bench=options.bench,
        fallback_credential=options.credential,
        service_keys=options.service_keys,
    )
    explicit_override = bool(
        str((options.service_keys or {}).get("api_key") or "").strip()
    ) or _uses_custom_api_key_env(options.model_profile)
    return start_task(
        folder,
        TaskStartOptions(
            bench=options.bench,
            sut=options.sut,
            revision=options.revision,
            config=task["config"],
            key=creds.get("api_key", ""),
            service_keys=creds,
            max_concurrent=options.max_concurrent,
            kit=options.kit,
            allow_local_sut=options.allow_local_sut,
            explicit_api_key_override=explicit_override,
        ),
    )


def list_task_artifacts(folder: Path) -> dict[str, Any]:
    """List top-level and canonical artifact files under ``folder/run``."""
    run_dir = Path(folder) / "run"
    items: list[dict[str, Any]] = []
    if run_dir.is_dir():
        for path in sorted(run_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(run_dir).as_posix()
            try:
                st = path.stat()
            except OSError:
                continue
            items.append({"path": rel, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
            if len(items) >= 500:
                break
    return {"task_id": Path(folder).name, "count": len(items), "artifacts": items}


def list_task_reports(folder: Path) -> dict[str, Any]:
    """List available generated report files for a task."""
    run_dir = Path(folder) / "run"
    tid = Path(folder).name
    files: dict[str, dict[str, Any]] = {}
    for ext in ("html", "json", "md"):
        cand = run_dir / f"daily_eval_report.{ext}"
        if cand.is_file():
            files[ext] = {
                "url": f"/reports/{tid}/daily_eval_report.{ext}",
                "size": cand.stat().st_size,
            }
    return {"task_id": tid, "has_report": "json" in files, "files": files}


def sut_revision(sut: Path) -> str:
    """Return checked-out git SHA of ``sut`` or 'unknown'."""
    return environments.checkout_revision(sut) or "unknown"


def sut_tags(sut: Path, revision: str) -> list[str]:
    """Return git tags pointing at ``revision`` in ``sut``."""
    if not revision or revision == "unknown":
        return []
    res = subprocess.run(
        ["git", "-C", str(sut), "tag", "--points-at", revision],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]
