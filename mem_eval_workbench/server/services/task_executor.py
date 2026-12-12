"""Single-task worker execution using mem_eval_workbench.daily.* directly."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import file_lock
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval_workbench.daily.runtime_config import prepend_sut_pythonpath, with_sut_pythonpath
from mem_eval_workbench.server.config import (
    DEFAULT_EMBED_ENDPOINT,
    DEFAULT_EMBED_MODEL,
    default_kit_root,
)
from mem_eval_workbench.server.services import task_store as store
from mem_eval_workbench.server.services.daily_suite_builder import (
    TargetBuildOptions,
    build_fixtures_target,
    build_target_entry,
    write_suite,
)
from mem_eval_workbench.server.services.profile_store import load_local_env_values
from mem_eval_workbench.server.services.report_projection import task_report_summary

logger = logging.getLogger(__name__)


def _open_backend_context(cfg: Mapping[str, Any], folder: Path):
    use_ephemeral = (
        cfg.get("subject_id", "agent_memory") == "agent_memory"
        and cfg.get("backend_mode") == "ephemeral-docker"
    )
    if not use_ephemeral:
        return nullcontext(None)
    from mem_eval_workbench.daily.backend_container import ephemeral_backend

    image = str((cfg.get("environment") or {}).get("backend_image") or "")
    return ephemeral_backend(
        run_dir=Path(folder) / "run",
        target_id=f"console-{Path(folder).name[:8]}",
        image=image or None,
    )


@contextmanager
def _scoped_env(updates: Mapping[str, str]) -> Iterator[None]:
    previous: dict[str, str | None] = {key: os.environ.get(key) for key in updates}
    os.environ.update(updates)
    try:
        yield
    finally:
        for key, old_val in previous.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val


def _resolve_custom_sut(
    task_folder: Path,
    task: dict[str, Any],
    *,
    bench_root: Path,
    sut_path: Path,
    allow_local_sut: bool,
) -> Path:
    cfg = task["config"]
    if str(cfg.get("subject_id") or "agent_memory") != "agent_memory":
        return sut_path
    src_cfg = cfg.get("sut_source")
    from mem_eval_workbench.daily.sut_source import (
        SutResolveOptions,
        is_custom_sut_source,
        prepare_sut_checkout,
    )

    if not is_custom_sut_source(src_cfg):
        return sut_path
    resolved = prepare_sut_checkout(
        bench_root,
        repo_url=str((src_cfg or {}).get("repo_url") or ""),
        ref=str((src_cfg or {}).get("ref") or ""),
        options=SutResolveOptions(
            allow_local=allow_local_sut,
            materialize=True,
            base_sut=sut_path,
        ),
    )
    checkout_dir = str(resolved.get("checkout_dir") or "").strip()
    effective = Path(checkout_dir).resolve() if checkout_dir else sut_path
    if resolved.get("commit"):
        task["sut_revision"] = str(resolved["commit"])
    task["sut_source_resolved"] = {
        "repo_url": resolved.get("repo_url", ""),
        "repo_label": resolved.get("repo_label", ""),
        "ref": resolved.get("ref", ""),
        "sut_branch": resolved.get("sut_branch", ""),
        "sut_mr": resolved.get("sut_mr", ""),
        "commit": resolved.get("commit", ""),
        "short_commit": resolved.get("short_commit", ""),
        "subject": resolved.get("subject", ""),
        "is_official_main": bool(resolved.get("is_official_main", False)),
        "deps_changed": bool(resolved.get("deps_changed", False)),
        "deps_warning": resolved.get("deps_warning", ""),
    }
    store.write_json(task_folder / "task.json", task)
    return effective


def _build_execution_env(
    cfg: Mapping[str, Any],
    task: Mapping[str, Any],
    paths: Mapping[str, Path],
    *,
    use_ephemeral: bool,
) -> dict[str, str]:
    kit_root = paths["kit"]
    bench_root = paths["bench"]
    effective_sut = paths["sut"]
    task_folder = paths["folder"]
    subject = str(cfg.get("subject_id") or "agent_memory")
    cache_scope = str(cfg.get("cache_scope") or "isolated")
    is_shared = cache_scope in {"shared", "shared_ro"}
    cache_dir = (bench_root / "cache") if is_shared else (task_folder / "cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {
        "MINI8_KIT": str(kit_root),
        "MINI8_SUT": str(effective_sut),
        "PYTHONPATH": prepend_sut_pythonpath(effective_sut, os.environ.get("PYTHONPATH", "")),
        "MINI8_DATA": str(bench_root / "datasets"),
        "MINI8_WORK": str(bench_root / "env"),
        "MINI8_CACHE_DIR": str(cache_dir),
        "DAILY_BENCH_ROOT": str(bench_root),
        "MINI8_BACKEND_MODE": "external",
        "PYTHONUNBUFFERED": "1",
    }
    sut_rev = str(task.get("sut_revision") or "").strip()
    if sut_rev and sut_rev != "unknown":
        env["MINI8_SUT_REV"] = sut_rev
    resolved_src = task.get("sut_source_resolved")
    if subject == "agent_memory" and isinstance(resolved_src, Mapping):
        env.update(
            MINI8_SUT_REPO=str(resolved_src.get("repo_url") or ""),
            MINI8_SUT_REF=str(resolved_src.get("ref") or ""),
            MINI8_SUT_BRANCH_LABEL=str(resolved_src.get("sut_branch") or ""),
            MINI8_SUT_MR=str(resolved_src.get("sut_mr") or ""),
            MINI8_SUT_NON_PRIMARY="false" if resolved_src.get("is_official_main") else "true",
        )
    if subject == "agent_memory" and not use_ephemeral:
        redis_port = int(cfg.get("redis_port") or 16483)
        es_port = int(cfg.get("es_port") or 19200)
        milvus_port = int(cfg.get("milvus_port") or 19539)
        env.update(
            REDIS_HOST=os.environ.get("REDIS_HOST") or "127.0.0.1",
            REDIS_PORT=str(redis_port),
            ES_URL=f"http://127.0.0.1:{es_port}",
            ES_HOSTS=f"http://127.0.0.1:{es_port}",
            MILVUS_LOW=f"http://127.0.0.1:{milvus_port}",
            MILVUS_HIGH=f"http://127.0.0.1:{milvus_port}",
        )
    local_vals = load_local_env_values(kit=kit_root, bench=bench_root, base_env=os.environ)
    if os.environ.get("MINI8_DISABLE_KEY_POOL") != "1":
        for key_var in ("MINI8_PROVIDER_KEYS_FILE", "MINI8_PROVIDER_KEYS"):
            if not os.environ.get(key_var) and local_vals.get(key_var):
                env[key_var] = local_vals[key_var]
    for k, fallback in (
        ("EMBED_BASE_URL", DEFAULT_EMBED_ENDPOINT),
        ("EMBED_MODEL_NAME", DEFAULT_EMBED_MODEL),
        ("EMBED_API_KEY", "ollama"),
    ):
        if not os.environ.get(k):
            env[k] = local_vals.get(k) or fallback
    return env


def _run_competitor_via_daily(
    suite_path: Path,
    target: Any,
    folder: Path,
    bench: Path,
) -> int:
    from mem_eval_workbench.daily.competitors.memory_run import (
        CompetitorMemoryOptions,
        run_competitor_memory,
    )
    from mem_eval_workbench.daily.competitors.score import (
        CompetitorScoreOptions,
        score_competitor,
    )
    from mem_eval_workbench.daily.run_target import prepare_target

    run_dir = Path(folder) / "run"
    frozen_dir = Path(folder) / "frozen"
    kit_dir = Path(os.environ.get("MINI8_KIT") or default_kit_root()).resolve()
    cache_dir = Path(os.environ.get("MINI8_CACHE_DIR") or (Path(folder) / "cache")).resolve()
    env_dir = Path(os.environ.get("MINI8_WORK") or (Path(bench).resolve() / "env")).resolve()
    run_date = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")

    prep_rc = int(prepare_target(frozen_dir, suite_config=suite_path, target_id="fixtures"))
    if prep_rc != 0:
        return prep_rc
    mem_rc = int(
        run_competitor_memory(
            target,
            options=CompetitorMemoryOptions(
                out_dir=run_dir,
                frozen_dir=frozen_dir,
                env_dir=env_dir,
                kit_dir=kit_dir,
                run_date=run_date,
                cache_dir=cache_dir,
            ),
        )
    )
    if mem_rc not in (0, 3):
        return mem_rc
    score_rc = int(
        score_competitor(
            target,
            options=CompetitorScoreOptions(
                out_dir=run_dir,
                frozen_dir=frozen_dir,
                cache_dir=cache_dir,
            ),
        )
    )
    return 3 if (mem_rc == 3 or score_rc == 3) else score_rc


def _run_target_via_daily(
    suite_path: Path,
    folder: Path,
    bench: Path,
    sut: Path,
) -> int:
    _ = sut
    from mem_eval_workbench.daily.suite_config import load_suite_config

    suite_cfg = load_suite_config(suite_path)
    target = next((t for t in suite_cfg.targets if t.enabled), suite_cfg.targets[0])
    if target.subject_type != "agent_memory":
        return _run_competitor_via_daily(suite_path, target, folder, bench)
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "mem_eval_workbench.daily.run_target",
        "run",
        str(Path(folder) / "run"),
        "--suite-config",
        str(suite_path),
        "--target",
        target.id,
    ]
    return int(subprocess.run(cmd, env=with_sut_pythonpath(os.environ), check=False).returncode)


def execute_task(
    folder: Path,
    *,
    kit: Path | None = None,
    bench: Path,
    sut: Path,
    allow_local_sut: bool | None = None,
) -> int:
    """Execute one workbench task folder end-to-end as a worker process."""
    kit_root = Path(kit or default_kit_root()).resolve()
    bench_root = Path(bench).resolve()
    sut_path = Path(sut).resolve()
    task_folder = Path(folder).resolve()
    allow_local = (
        allow_local_sut
        if allow_local_sut is not None
        else os.getenv("MINI8_ALLOW_LOCAL_SUT", "").strip().lower() in {"1", "true", "yes"}
    )
    with store.lock_task(task_folder):
        with file_lock(task_folder.parent / ".launch.lock"):
            task = store.read_task(task_folder)
            if task.get("status") == "stopping":
                return 1
            cfg = task["config"]
            task["status"] = "running"
            task["pid"] = os.getpid()
            task.setdefault("started", store.now_iso())
            store.write_json(task_folder / "task.json", task)

        exit_code = 1
        use_ephemeral = (
            cfg.get("subject_id", "agent_memory") == "agent_memory"
            and cfg.get("backend_mode") == "ephemeral-docker"
        )
        try:
            effective_sut = _resolve_custom_sut(
                task_folder,
                task,
                bench_root=bench_root,
                sut_path=sut_path,
                allow_local_sut=allow_local,
            )
            base_env = _build_execution_env(
                cfg,
                task,
                {
                    "kit": kit_root,
                    "bench": bench_root,
                    "sut": effective_sut,
                    "folder": task_folder,
                },
                use_ephemeral=use_ephemeral,
            )
            with _open_backend_context(cfg, task_folder) as backend_ep:
                ep_env = backend_ep.env_overrides() if backend_ep is not None else {}
                run_env = {**base_env, **ep_env}
                suite_path = write_suite(
                    task_folder,
                    kit_root,
                    cfg,
                    options=TargetBuildOptions(
                        backend=backend_ep,
                        model_profile=task.get("model_profile"),
                        profile_metadata=task.get("profile_metadata"),
                    ),
                )
                with _scoped_env(run_env):
                    exit_code = _run_target_via_daily(
                        suite_path, task_folder, bench_root, effective_sut
                    )
        except Exception as exc:
            logger.exception("Task execution failed task_id=%s: %s", task["id"], exc)
            task["error"] = str(exc)
            exit_code = 1
        finally:
            task["ended"] = store.now_iso()
            task["has_report"] = task_report_summary(task_folder) is not None
            if exit_code == 0 and not task["has_report"]:
                task["error"] = "执行器已退出，未找到有效的评测报告"
                exit_code = 1
            task["status"] = "succeeded" if exit_code == 0 else "failed"
            if use_ephemeral:
                task["ephemeral_backend_destroyed"] = True
            with file_lock(task_folder.parent / ".launch.lock"):
                current = store.read_task(task_folder)
                if current.get("status") == "stopping":
                    task["status"] = "stopped"
                    task["stop_requested_at"] = current.get("stop_requested_at")
                store.write_json(task_folder / "task.json", task)
        return exit_code


__all__ = [
    "TargetBuildOptions",
    "build_fixtures_target",
    "build_target_entry",
    "execute_task",
    "write_suite",
]
