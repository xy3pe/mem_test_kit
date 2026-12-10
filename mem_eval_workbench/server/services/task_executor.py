"""Single-task worker execution using mem_eval_workbench.daily.* directly (no ContextVar hacks)."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import yaml

from mem_eval_workbench.server.config import (
    DEFAULT_EMBED_ENDPOINT,
    DEFAULT_EMBED_MODEL,
    default_kit_root,
)
from mem_eval_workbench.server.services import sampling_service as sampling
from mem_eval_workbench.server.services import task_store as store

logger = logging.getLogger(__name__)


def build_target_entry(
    folder: Path,
    kit: Path,
    cfg: Mapping[str, Any],
    *,
    model_profile: Mapping[str, Any] | None = None,
    profile_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate a workbench task config into a single daily-suite target entry."""
    subject = str(cfg.get("subject_id") or "agent_memory")
    sampling_path, sampling_doc = sampling.sampling_contract(kit, cfg["sample"])
    if sampling_doc is not None:
        sampling_path = Path(folder) / "sampling.yml"
        sampling_path.write_text(
            yaml.safe_dump(sampling_doc, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    roles = (model_profile or {}).get("roles") if isinstance(model_profile, Mapping) else {}
    main_llm = (roles or {}).get("memory_llm") or {}
    emb = (roles or {}).get("embedding") or {}
    entry: dict[str, Any] = {
        "id": f"{subject}__console_{Path(folder).name[:12]}",
        "enabled": True,
        "subject_id": subject,
        "subject_name": str(cfg.get("name") or subject),
        "subject_type": subject,
        "config_group": f"console_{Path(folder).name[:12]}",
        "cutoffs": [int(cfg.get("cutoff") or 10)],
        "primary_cutoff": int(cfg.get("cutoff") or 10),
        "workers": int(cfg.get("workers") or 1),
        "sampling_config": str(sampling_path),
        "llm": {
            "model": str(main_llm.get("model") or cfg["model"]),
            "endpoint": str(main_llm.get("base_url") or cfg["endpoint"]),
            "max_tokens": int(main_llm.get("max_tokens") or cfg["max_tokens"]),
            "temperature": float(main_llm.get("temperature") or 0.0),
            "thinking_enabled": bool(main_llm.get("thinking_enabled", False)),
            "reasoning_effort": str(main_llm.get("reasoning_effort") or ""),
        },
        "embedding": {
            "model": str(emb.get("model") or DEFAULT_EMBED_MODEL),
            "endpoint": str(emb.get("base_url") or DEFAULT_EMBED_ENDPOINT),
            "dimensions": int(emb.get("dimensions") or 1024),
        },
    }
    if subject == "agent_memory":
        entry["system_params"] = {
            "engine": cfg.get("engine", "in_memory"),
            "access_mode": cfg.get("access_mode", "sdk"),
            "infer": bool(cfg.get("infer", False)),
            "classifier": str(cfg.get("classifier") or "keyword"),
            "query_rewrite_enabled": bool(cfg.get("rewrite", False)),
            "overrides": dict(cfg.get("overrides") or {}),
        }
    else:
        entry["system_params"] = dict(cfg.get("system_params") or {})
    if profile_metadata:
        entry["profile_metadata"] = dict(profile_metadata)
    return entry


def write_suite(
    folder: Path,
    kit: Path,
    cfg: Mapping[str, Any],
    *,
    model_profile: Mapping[str, Any] | None = None,
    profile_metadata: Mapping[str, Any] | None = None,
) -> Path:
    """Materialize ``suite.yml`` inside ``folder`` for the task worker."""
    target = build_target_entry(
        folder,
        kit,
        cfg,
        model_profile=model_profile,
        profile_metadata=profile_metadata,
    )
    suite_doc = {"suite_version": 2, "timezone": "Asia/Shanghai", "targets": [target]}
    suite_path = Path(folder) / "suite.yml"
    suite_path.write_text(
        yaml.safe_dump(suite_doc, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return suite_path


def _open_backend_context(cfg: Mapping[str, Any], folder: Path):
    use_ephemeral = (
        cfg.get("subject_id", "agent_memory") == "agent_memory"
        and cfg.get("backend_mode") == "ephemeral-docker"
    )
    if not use_ephemeral:
        return nullcontext(None)
    from mem_eval_workbench.daily.backend_container import ephemeral_backend

    image = str((cfg.get("environment") or {}).get("backend_image") or "")
    return ephemeral_backend(run_dir=Path(folder) / "run", image=image or None)


def _run_target_via_daily(
    suite_path: Path,
    folder: Path,
    bench: Path,
    sut: Path,
) -> int:
    _ = (bench, sut)
    from mem_eval_workbench.daily.run_target import run_target
    from mem_eval_workbench.daily.suite_config import load_suite_config

    suite_cfg = load_suite_config(suite_path)
    target_id = suite_cfg.targets[0].id
    return int(
        run_target(
            Path(folder) / "run",
            suite_config=suite_path,
            target_id=target_id,
        )
    )


def execute_task(
    folder: Path,
    *,
    kit: Path | None = None,
    bench: Path,
    sut: Path,
) -> int:
    """Execute one workbench task folder end-to-end as a worker process."""
    kit_root = Path(kit or default_kit_root()).resolve()
    task_folder = Path(folder).resolve()
    with store.lock_task(task_folder):
        task = store.read_task(task_folder)
        cfg = task["config"]
        task["status"] = "running"
        task["pid"] = os.getpid()
        task.setdefault("started", store.now_iso())
        store.write_json(task_folder / "task.json", task)
        suite_path = write_suite(
            task_folder,
            kit_root,
            cfg,
            model_profile=task.get("model_profile"),
            profile_metadata=task.get("profile_metadata"),
        )
        exit_code = 1
        try:
            with _open_backend_context(cfg, task_folder):
                exit_code = _run_target_via_daily(suite_path, task_folder, bench, sut)
        except Exception as exc:
            logger.exception("Task execution failed task_id=%s: %s", task["id"], exc)
            task["error"] = str(exc)
            exit_code = 1
        finally:
            task["ended"] = store.now_iso()
            task["has_report"] = (task_folder / "run" / "daily_eval_report.json").is_file()
            task["status"] = "succeeded" if exit_code == 0 else "failed"
            if cfg.get("backend_mode") == "ephemeral-docker":
                task["ephemeral_backend_destroyed"] = True
            store.write_json(task_folder / "task.json", task)
        return exit_code
