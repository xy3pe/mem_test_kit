"""Per-target execution orchestration for Agent Memory and competitor targets."""

from __future__ import annotations

import json
import shutil
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.lifecycle import (
    PublishSnapshotRequest,
    copy_snapshot_backend_data,
    lookup_snapshot,
    probe_construction_fingerprint,
    publish_snapshot,
    resolve_history_store_policy,
)
from mem_eval_workbench.daily.backend_container import ephemeral_backend
from mem_eval_workbench.daily.runner_deadlines import ExecutorFn, default_subprocess_exec
from mem_eval_workbench.daily.runner_index import validate_frozen_dir, validate_run_tag
from mem_eval_workbench.daily.runtime_config import with_sut_pythonpath
from mem_eval_workbench.daily.suite_config import REPO_ROOT, SuiteConfig, TargetConfig


def contract_key(target: TargetConfig) -> tuple[str, str]:
    """Return ``(sampling_config_sha256, longmemeval_granularity)`` for selection sharing."""
    return (sha256_file(target.sampling_config), target.longmemeval_granularity)


def ensure_competitor_frozen_dir(
    target: TargetConfig,
    *,
    suite: SuiteConfig,
    date_dir: Path,
    ctx: dict[str, Any],
) -> Path:
    """Resolve, validate, or prepare shared frozen canonical fixtures for a competitor target."""
    cfg_sha, gran = contract_key(target)
    frozen_override: Path | None = ctx["frozen_override"]
    if frozen_override is not None:
        validate_frozen_dir(frozen_override, expected_config_sha=cfg_sha, expected_granularity=gran)
        return frozen_override

    prepared_map: dict[tuple[str, str], Path] = ctx["prepared_frozen_by_contract"]
    existing_prepared = prepared_map.get((cfg_sha, gran))
    if existing_prepared is not None:
        validate_frozen_dir(
            existing_prepared, expected_config_sha=cfg_sha, expected_granularity=gran
        )
        return existing_prepared

    validated_tag = validate_run_tag(ctx["run_tag"])
    tag_suffix = f"_{validated_tag}" if validated_tag else ""
    shared = date_dir / f"_frozen_selection_{cfg_sha[:8]}_{gran}{tag_suffix}"
    has_existing = (
        (shared / "mini8-selection-manifest.json").is_file()
        or (shared / "artifacts/canonical/queries").is_dir()
        or (shared / "artifacts/canonical/histories").is_dir()
    )
    if has_existing:
        validate_frozen_dir(shared, expected_config_sha=cfg_sha, expected_granularity=gran)
        prepared_map[(cfg_sha, gran)] = shared
        return shared

    prep_target: TargetConfig | None = None
    fallback_target: TargetConfig | None = None
    for cand in suite.targets:
        if cand.subject_type != "agent_memory":
            continue
        if fallback_target is None:
            fallback_target = cand
        if (
            cand.sampling_config == target.sampling_config
            and cand.longmemeval_granularity == target.longmemeval_granularity
        ):
            prep_target = cand
            break
    prep_target = prep_target or fallback_target
    if prep_target is None:
        raise RuntimeError(
            "Cannot auto-prepare frozen canonical fixtures without an "
            "agent_memory target or --frozen-dir"
        )
    env_builder = ctx["target_environment"]
    prep_env = env_builder(
        prep_target if prep_target.profile_metadata.get("model_profile_id") else target
    )
    prep_env["MINI8_SAMPLING_CONFIG"] = str(target.sampling_config)
    prep_cmd = [
        sys.executable,
        "-B",
        "-m",
        "mem_eval_workbench.daily.run_target",
        "prepare",
        str(shared),
        "--suite-config",
        str(suite.config_path),
        "--target",
        prep_target.id,
        "--run-date",
        ctx["logical_run_date"],
    ]
    prep_rc = ctx["executor"](prep_cmd, REPO_ROOT, prep_env)
    if prep_rc != 0:
        raise RuntimeError(f"Failed to prepare shared frozen selection (exit {prep_rc})")
    validate_frozen_dir(shared, expected_config_sha=cfg_sha, expected_granularity=gran)
    prepared_map[(cfg_sha, gran)] = shared
    return shared


def _mark_ephemeral_destroyed(out_dir: Path) -> None:
    spec_path = out_dir / "run-spec.json"
    if not spec_path.is_file():
        return
    try:
        spec_doc = json.loads(spec_path.read_text(encoding="utf-8"))
        if isinstance(spec_doc, dict):
            spec_doc["ephemeral_backend_destroyed"] = True
            atomic_write_json(spec_path, spec_doc, mode=0o644)
    except (OSError, ValueError):
        return


def _try_prepare_history_reuse(
    target: TargetConfig,
    out_dir: Path,
    target_env: dict[str, str],
    *,
    ctx: dict[str, Any],
    effective_keep_data: bool,
) -> dict[str, Any]:
    suite: SuiteConfig = ctx["suite"]
    logical_run_date: str = ctx["logical_run_date"]
    state: dict[str, Any] = {
        "reuse_lease": None,
        "reused_seed_dir": None,
        "snapshot_staging_dir": None,
        "fp_info": None,
        "reuse_policy": None,
        "cache_dir": Path(target_env.get("MINI8_CACHE_DIR") or (REPO_ROOT / "cache")),
    }
    reuse_policy = resolve_history_store_policy(llm_cache_mode=target.cache.llm_cache_mode)
    state["reuse_policy"] = reuse_policy
    if not (reuse_policy.allow_read or reuse_policy.allow_write):
        return state
    fp_cmd = [
        sys.executable,
        "-B",
        "-m",
        "mem_eval_workbench.daily.run_target",
        "fingerprint",
        str(out_dir),
        "--suite-config",
        str(suite.config_path),
        "--target",
        target.id,
        "--run-date",
        logical_run_date,
    ]
    fp_info = probe_construction_fingerprint(fp_cmd, cwd=REPO_ROOT, env=target_env)
    state["fp_info"] = fp_info
    if not (fp_info and fp_info.get("eligible")):
        return state
    lease = None
    if reuse_policy.allow_read:
        lease = lookup_snapshot(
            state["cache_dir"],
            str(fp_info["construction_fingerprint"]),
            sut_commit=str(fp_info.get("sut_commit") or ""),
            backend_image=str(fp_info.get("backend_image") or ""),
            expected_history_ids=fp_info.get("history_ids") or (),
        )
    if lease is not None:
        state["reuse_lease"] = lease
        state["reused_seed_dir"] = copy_snapshot_backend_data(
            lease.snapshot, out_dir / ".reused-backend-data"
        )
        target_env["MINI8_REUSED_HISTORY_STORE_DIR"] = str(lease.snapshot.snapshot_dir)
    elif reuse_policy.allow_write:
        state["snapshot_staging_dir"] = (
            (out_dir / "backend-data")
            if effective_keep_data
            else (out_dir / ".history-snapshot-staging")
        )
    return state


def _cleanup_history_reuse(
    out_dir: Path,
    reuse_state: dict[str, Any],
    *,
    effective_keep: bool,
    interrupted: bool,
    backend_entered: bool,
) -> None:
    if reuse_state["reuse_lease"] is not None:
        reuse_state["reuse_lease"].close()
    reused_seed = reuse_state["reused_seed_dir"]
    if reused_seed is not None and reused_seed.exists():
        shutil.rmtree(reused_seed, ignore_errors=True)
    staging = reuse_state["snapshot_staging_dir"]
    fp_info = reuse_state["fp_info"]
    policy = reuse_state["reuse_policy"]
    can_publish = (
        staging is not None
        and fp_info is not None
        and policy is not None
        and policy.allow_write
        and not interrupted
    )
    if can_publish:
        try:
            ident_path = out_dir / "mini8-run.json"
            if ident_path.is_file():
                ident_doc = json.loads(ident_path.read_text(encoding="utf-8"))
                publish_snapshot(
                    reuse_state["cache_dir"],
                    PublishSnapshotRequest(
                        construction_fingerprint=str(fp_info["construction_fingerprint"]),
                        sut_commit=str(fp_info.get("sut_commit") or ""),
                        backend_image=str(fp_info.get("backend_image") or ""),
                        source_run_id=str(ident_doc.get("run_id") or ""),
                        run_dir=out_dir,
                        backend_data_dir=staging,
                        expected_history_ids=fp_info.get("history_ids") or (),
                        policy=policy,
                        move_backend_data=not effective_keep,
                    ),
                )
        except (OSError, ValueError):
            pass
    if staging is not None and not effective_keep and staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    if backend_entered and not effective_keep:
        _mark_ephemeral_destroyed(out_dir)


def _run_agent_memory_commands(
    target: TargetConfig,
    out_dir: Path,
    target_env: dict[str, str],
    ctx: dict[str, Any],
) -> int:
    executor: ExecutorFn = ctx["executor"]
    suite: SuiteConfig = ctx["suite"]
    logical_run_date: str = ctx["logical_run_date"]
    base_cmd = [sys.executable, "-B", "-m", "mem_eval_workbench.daily.run_target"]
    prep_cmd = [
        *base_cmd,
        "prepare",
        str(out_dir),
        "--suite-config",
        str(suite.config_path),
        "--target",
        target.id,
        "--run-date",
        logical_run_date,
    ]
    rc = executor(prep_cmd, REPO_ROOT, target_env)
    if rc != 0:
        return rc
    ctx["prepared_frozen_by_contract"].setdefault(contract_key(target), out_dir)
    run_cmd = [
        *base_cmd,
        "run",
        str(out_dir),
        "--suite-config",
        str(suite.config_path),
        "--target",
        target.id,
        "--run-date",
        logical_run_date,
    ]
    soft_dl = ctx["target_soft_deadline"]
    hard_dl = ctx["target_hard_deadline"]
    limit_s = ctx["target_limit_seconds"]
    if soft_dl is not None and hard_dl is not None:
        run_cmd.extend(
            [
                "--deadline-epoch",
                str(soft_dl),
                "--hard-deadline-epoch",
                str(hard_dl),
                "--time-limit-seconds",
                str(limit_s),
            ]
        )
        target_env["_MINI8_SUBPROCESS_HARD_DEADLINE"] = str(hard_dl + 180.0)
    return executor(run_cmd, REPO_ROOT, target_env)


def execute_agent_memory_target(
    target: TargetConfig,
    out_dir: Path,
    target_env: dict[str, str],
    *,
    ctx: dict[str, Any],
) -> int:
    """Prepare and run one ``agent_memory`` target with optional ephemeral Docker backend."""
    if ctx["retry_failed"]:
        raise RuntimeError(
            "--retry-failed is supported for competitor targets only; "
            "rerun without --retry-failed into a new append-only directory"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    target_env = with_sut_pythonpath(target_env)
    backend_mode = target_env.get("MINI8_BACKEND_MODE", "").strip().lower()
    keep_override = ctx["keep_backend_data"]
    effective_keep = (
        bool(keep_override)
        if keep_override is not None
        else target_env.get("MINI8_KEEP_BACKEND_DATA", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    use_ephemeral = backend_mode == "ephemeral-docker"
    target_env.pop("MINI8_REUSED_HISTORY_STORE_DIR", None)

    reuse_state: dict[str, Any] = {
        "reuse_lease": None,
        "reused_seed_dir": None,
        "snapshot_staging_dir": None,
        "fp_info": None,
        "reuse_policy": None,
        "cache_dir": Path(target_env.get("MINI8_CACHE_DIR") or (REPO_ROOT / "cache")),
    }
    if use_ephemeral and ctx["executor"] is default_subprocess_exec:
        reuse_state = _try_prepare_history_reuse(
            target, out_dir, target_env, ctx=ctx, effective_keep_data=effective_keep
        )

    backend_ctx = (
        ephemeral_backend(
            out_dir,
            target_id=target.id,
            keep_data=bool(effective_keep or reuse_state["snapshot_staging_dir"] is not None),
            seed_data_dir=reuse_state["reused_seed_dir"],
            data_dir_override=reuse_state["snapshot_staging_dir"],
        )
        if use_ephemeral
        else nullcontext(None)
    )
    backend_entered = False
    interrupted = False
    try:
        with backend_ctx as backend_ep:
            backend_entered = use_ephemeral
            if backend_ep is not None:
                target_env.update(backend_ep.env_overrides())
            return _run_agent_memory_commands(target, out_dir, target_env, ctx)
    except KeyboardInterrupt:
        interrupted = True
        raise
    finally:
        _cleanup_history_reuse(
            out_dir,
            reuse_state,
            effective_keep=effective_keep,
            interrupted=interrupted,
            backend_entered=backend_entered,
        )


def execute_competitor_target(
    target: TargetConfig,
    out_dir: Path,
    target_env: dict[str, str],
    *,
    ctx: dict[str, Any],
) -> tuple[int, Path]:
    """Run retrieval and QA/judge scoring for one competitor target."""
    out_dir.mkdir(parents=True, exist_ok=True)
    suite: SuiteConfig = ctx["suite"]
    active_frozen = ensure_competitor_frozen_dir(
        target, suite=suite, date_dir=ctx["date_dir"], ctx=ctx
    )
    soft_dl = ctx["target_soft_deadline"]
    hard_dl = ctx["target_hard_deadline"]
    limit_s = ctx["target_limit_seconds"]
    if hard_dl is not None:
        target_env["_MINI8_SUBPROCESS_HARD_DEADLINE"] = str(hard_dl + 120.0)
    mem_cmd = [
        sys.executable,
        "-B",
        "-m",
        "mem_eval_workbench.daily.competitors.memory_run",
        "--suite-config",
        str(suite.config_path),
        "--target",
        target.id,
        "--frozen-dir",
        str(active_frozen),
        "--out",
        str(out_dir),
        "--run-date",
        ctx["logical_run_date"],
    ]
    if soft_dl is not None:
        mem_cmd.extend(["--deadline-epoch", str(soft_dl), "--time-limit-seconds", str(limit_s)])
    executor: ExecutorFn = ctx["executor"]
    mem_rc = executor(mem_cmd, REPO_ROOT, target_env)
    if mem_rc not in (0, 3):
        return mem_rc, active_frozen

    score_env = dict(target_env)
    if hard_dl is not None:
        deadline_val = max(hard_dl + 120.0, time.time() + 120.0)
        score_env["_MINI8_SUBPROCESS_HARD_DEADLINE"] = str(deadline_val)
    score_cmd = [
        sys.executable,
        "-B",
        "-m",
        "mem_eval_workbench.daily.competitors.score",
        "--suite-config",
        str(suite.config_path),
        "--target",
        target.id,
        "--frozen-dir",
        str(active_frozen),
        "--out",
        str(out_dir),
    ]
    if ctx["retry_failed"]:
        score_cmd.append("--retry-failed")
    if soft_dl is not None:
        score_cmd.extend(["--deadline-epoch", str(soft_dl), "--time-limit-seconds", str(limit_s)])
    score_rc = executor(score_cmd, REPO_ROOT, score_env)
    final_rc = 3 if (mem_rc == 3 or score_rc == 3) else score_rc
    return final_rc, active_frozen


__all__ = [
    "contract_key",
    "ensure_competitor_frozen_dir",
    "execute_agent_memory_target",
    "execute_competitor_target",
]
