"""Prepare, run, or fingerprint one Agent Memory evaluation target."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.hashing import sha256_file
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.engine.launcher import (
    CanonicalSourcePaths,
    build_daily_source_registry,
    materialize_daily_selection,
)
from mem_eval.engine.lifecycle import (
    ConstructionFingerprintInput,
    compute_construction_fingerprint,
    is_construction_eligible_for_snapshot,
)
from mem_eval.engine.method_profile import (
    compile_canonical_to_memory_api,
    split_launch_identity,
)
from mem_eval_workbench.daily.backend_container import DEFAULT_BACKEND_IMAGE
from mem_eval_workbench.daily.run_target_bootstrap import (
    apply_target_env,
    apply_target_memory_config,
    commit_run_spec,
    freeze_selection,
    git_revision,
    persona_hashes,
    write_immutable,
)
from mem_eval_workbench.daily.run_target_exec import build_source_paths, run_with_report
from mem_eval_workbench.daily.runtime_config import with_sut_pythonpath
from mem_eval_workbench.daily.suite_config import (
    DEFAULT_SUITE_CONFIG,
    REPO_ROOT,
    TargetConfig,
    load_suite_config,
)

HERE = Path(__file__).resolve().parent


@dataclass(frozen=True)
class TargetRunOptions:
    """Options shared by ``prepare_target``, ``run_target``, and ``probe_target_fingerprint``."""

    suite_config: Path | str = DEFAULT_SUITE_CONFIG
    target_id: str | None = None
    config_group: str | None = None
    run_date: str | None = None
    deadline_epoch: float | None = None
    hard_deadline_epoch: float | None = None
    time_limit_seconds: float | None = None


def _resolve_target(opts: TargetRunOptions) -> TargetConfig:
    suite = load_suite_config(opts.suite_config)
    selected = suite.select_targets(
        target_ids=(opts.target_id,) if opts.target_id else (),
        subjects=("agent_memory",),
        config_groups=(opts.config_group,) if opts.config_group else (),
        include_disabled=True,
    )
    if not selected:
        raise SystemExit(
            f"No agent_memory target matched target={opts.target_id!r}, "
            f"config_group={opts.config_group!r}"
        )
    if len(selected) > 1 and not opts.target_id and not opts.config_group:
        return selected[0]
    if len(selected) != 1:
        raise SystemExit(f"Ambiguous target selection: {[t.id for t in selected]}")
    return selected[0]


def _load_base_memory_config(kit_dir: Path) -> dict[str, Any]:
    candidates = [
        kit_dir / "configs" / "suites" / "longmemeval_0804.yml",
        REPO_ROOT / "configs" / "suites" / "longmemeval_0804.yml",
    ]
    chosen = next((p for p in candidates if p.is_file()), None)
    if chosen is None:
        raise FileNotFoundError("Base memory configuration longmemeval_0804.yml not found")
    return dict(yaml.safe_load(chosen.read_text(encoding="utf-8")))


def _prepare_target_context(
    mode: str,
    out_dir: Path,
    opts: TargetRunOptions,
) -> dict[str, Any]:
    target = _resolve_target(opts)
    apply_target_env(target)

    kit = Path(os.environ.get("MINI8_KIT", str(REPO_ROOT))).resolve()
    sut = Path(os.environ["MINI8_SUT"]).resolve()
    data = Path(os.environ["MINI8_DATA"]).resolve()
    kit_rev = git_revision(kit, expected=os.getenv("MINI8_KIT_REV", ""))
    sut_rev = git_revision(sut, expected=os.getenv("MINI8_SUT_REV", ""))
    os.environ["SUT_COMMIT"] = sut_rev

    paths = build_source_paths(data, kit)
    out = out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / "mini8-selection-manifest.json"
    if mode in ("prepare", "fingerprint") or not manifest_path.exists():
        freeze_selection(
            paths,
            manifest_path,
            sampling_path=target.sampling_config,
            granularity=target.longmemeval_granularity,
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    has_personamem = mode == "run" and "personamem" in manifest.get("raw_inputs", {})
    if has_personamem and (
        paths.personamem_root is None
        or persona_hashes(paths.personamem_root) != manifest["raw_inputs"]["personamem"]
    ):
        raise SystemExit("PersonaMem input differs from the prepared run.")

    base_config = _load_base_memory_config(kit)
    resolved_memory_cfg = apply_target_memory_config(base_config, target)
    method_params = dict(target.system_params)
    access_mode = str(method_params.get("access_mode", "sdk"))
    if access_mode not in ("sdk", "mcp"):
        raise ValueError(f"Unsupported access_mode: {access_mode!r}")
    os.environ["MINI8_ACCESS_MODE"] = access_mode
    if access_mode == "mcp":
        mcp_client = REPO_ROOT / "mem_eval" / "sut" / "mcp_client.py"
        if mcp_client.is_file():
            method_params["mcp_adapter"] = sha256_file(mcp_client)

    if "canonical_profile" in method_params and "sdk_profile_digest" not in method_params:
        compiled = compile_canonical_to_memory_api(
            resolved_memory_cfg["memory_api"],
            method_params["canonical_profile"],
            sut=sut,
            embedding_dimensions=target.embedding.dimensions,
        )
        resolved_memory_cfg = {"memory_api": compiled["memory_api"]}
        method_params["canonical_config_fingerprint"] = compiled["config_fingerprint"]
        if compiled.get("entity_schema_sha256"):
            method_params["schema_sha256"] = compiled["entity_schema_sha256"]

    return {
        "target": target,
        "kit": kit,
        "sut": sut,
        "kit_rev": kit_rev,
        "sut_rev": sut_rev,
        "paths": paths,
        "out": out,
        "manifest_path": manifest_path,
        "manifest": manifest,
        "resolved_memory_cfg": resolved_memory_cfg,
        "method_params": method_params,
        "access_mode": access_mode,
    }


def _collect_history_ids(
    manifest: dict[str, Any],
    paths: CanonicalSourcePaths,
    target: TargetConfig,
) -> list[str]:
    found_ids: set[str] = set()
    for src in (manifest.get("sources") or {}).values():
        for hid in src.get("history_ids") or ():
            if str(hid):
                found_ids.add(str(hid))
    history_ids = sorted(found_ids)
    if history_ids:
        return history_ids
    reg = build_daily_source_registry(
        paths,
        manifest["raw_inputs"],
        longmemeval_granularity=manifest["longmemeval_granularity"],
    )
    sels = materialize_daily_selection(
        sampling_config=yaml.safe_load(target.sampling_config.read_text(encoding="utf-8")),
        source_registry=reg,
        frozen_manifest=manifest,
    )
    return sorted({hist.history_id for bundle in sels.values() for hist in bundle.histories})


def probe_target_fingerprint(
    out_dir: Path,
    *,
    suite_config: Path | str | None = None,
    target_id: str | None = None,
    options: TargetRunOptions | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Compute construction fingerprint and snapshot eligibility for one target."""
    opts = _coerce_options(suite_config, target_id, options, kwargs)
    ctx = _prepare_target_context("fingerprint", out_dir, opts)
    target: TargetConfig = ctx["target"]
    resolved_memory_cfg: dict[str, Any] = ctx["resolved_memory_cfg"]
    access_mode: str = ctx["access_mode"]
    eligible, reason = is_construction_eligible_for_snapshot(
        resolved_memory_cfg["memory_api"], access_mode=access_mode
    )
    backend_image = os.getenv("MINI8_BACKEND_IMAGE", "").strip() or DEFAULT_BACKEND_IMAGE
    history_ids = _collect_history_ids(ctx["manifest"], ctx["paths"], target)
    code_hashes = {
        "message_visibility": sha256_file(REPO_ROOT / "mem_eval" / "sut" / "message_visibility.py"),
        "evolver_adapter": sha256_file(
            REPO_ROOT / "mem_eval" / "model_access" / "evolver_adapter.py"
        ),
        "worker": sha256_file(HERE / "deepseek_worker.py"),
    }
    fp_input = ConstructionFingerprintInput(
        memory_api=resolved_memory_cfg["memory_api"],
        sut_commit=ctx["sut_rev"],
        selection_manifest_sha256=sha256_file(ctx["manifest_path"]),
        backend_image=backend_image,
        construction_llm={
            "model": target.llm.model,
            "max_tokens": target.llm.max_tokens,
            "thinking_enabled": target.llm.thinking_enabled,
            "reasoning_effort": target.llm.reasoning_effort,
            "temperature": target.llm.temperature,
        },
        embedding={"model": target.embedding.model, "dimensions": target.embedding.dimensions},
        infer_enabled=os.getenv("MINI8_INFER_ENABLED", "true").lower() == "true",
        classifier=os.getenv("MINI8_CLASSIFIER", "llm"),
        access_mode=access_mode,
        sdk_uncapped=os.getenv("MINI8_SDK_UNCAPPED", "false").lower() == "true",
        schema_sha256=str(ctx["method_params"].get("schema_sha256") or ""),
        code_hashes=code_hashes,
    )
    construction_fp = compute_construction_fingerprint(fp_input)
    return {
        "construction_fingerprint": construction_fp,
        "eligible": eligible,
        "ineligible_reason": reason,
        "sut_commit": ctx["sut_rev"],
        "backend_image": backend_image,
        "history_ids": history_ids,
        "llm_cache_mode": target.cache.llm_cache_mode,
    }


def _build_identity_and_cmd(
    ctx: dict[str, Any],
    opts: TargetRunOptions,
) -> tuple[list[str], dict[str, Any]]:
    target: TargetConfig = ctx["target"]
    out: Path = ctx["out"]
    manifest_path: Path = ctx["manifest_path"]
    manifest: dict[str, Any] = ctx["manifest"]
    resolved_memory_cfg: dict[str, Any] = ctx["resolved_memory_cfg"]
    memory_config = out / "mini8-memory.json"
    write_immutable(memory_config, resolved_memory_cfg)

    method_params, method_memory, component_deployment = split_launch_identity(
        ctx["method_params"], resolved_memory_cfg
    )
    memory_digest = sha256_file(memory_config)
    if method_memory != resolved_memory_cfg:
        method_bytes = (
            json.dumps(method_memory, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        )
        memory_digest = hashlib.sha256(method_bytes.encode("utf-8")).hexdigest()

    method = canonical_sha256(
        {
            "target_id": target.id,
            "config_group": target.config_group,
            "cutoffs": list(target.cutoffs),
            "system_params": method_params,
            "launcher": sha256_file(HERE / "launch.py"),
            "worker": sha256_file(HERE / "deepseek_worker.py"),
            "query": sha256_file(HERE / "daily_query.py"),
            "message_visibility": sha256_file(
                REPO_ROOT / "mem_eval" / "sut" / "message_visibility.py"
            ),
            "cache_transport": sha256_file(HERE / "response_transport.py"),
            "kit": ctx["kit_rev"],
            "sut": ctx["sut_rev"],
            "memory_config": memory_digest,
            "manifest": sha256_file(manifest_path),
            "llm": {
                "model": target.llm.model,
                "max_tokens": target.llm.max_tokens,
                "thinking_enabled": target.llm.thinking_enabled,
                "reasoning_effort": target.llm.reasoning_effort,
                "temperature": target.llm.temperature,
            },
            "embedding": {
                "model": target.embedding.model,
                "dimensions": target.embedding.dimensions,
            },
        }
    )
    dep_keys = (
        "API_BASE",
        "JUDGE_BASE_URL",
        "EMBED_BASE_URL",
        "REDIS_HOST",
        "REDIS_PORT",
        "ES_HOSTS",
        "MILVUS_LOW",
        "MILVUS_HIGH",
    )
    deployment = canonical_sha256({k: os.environ.get(k, "") for k in dep_keys})
    if component_deployment:
        deployment = canonical_sha256([deployment, component_deployment])

    if target.judge_llm is not None:
        os.environ["JUDGE_MODEL"] = target.judge_llm.model
        os.environ["JUDGE_BASE_URL"] = target.judge_llm.endpoint
    if target.qa_llm is not None:
        os.environ["QA_MODEL_NAME"] = target.qa_llm.model
        os.environ["QA_BASE_URL"] = target.qa_llm.endpoint

    identity_path = out / "mini8-run.json"
    if not identity_path.exists():
        identity_doc: dict[str, Any] = {
            "run_id": f"daily-{target.subject_id}-{target.config_group}-{uuid.uuid4().hex[:12]}",
            "method_fingerprint": method,
            "deployment_id": deployment,
        }
        if target.profile_metadata:
            identity_doc["profile_metadata"] = dict(target.profile_metadata)
        write_immutable(identity_path, identity_doc)
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    if method != identity["method_fingerprint"] or deployment != identity["deployment_id"]:
        raise SystemExit(
            "The method or endpoints changed after prepare. Use a fresh output directory."
        )

    run_date = opts.run_date or datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    run_spec_base = target.to_run_spec(
        run_date=run_date,
        run_id=identity["run_id"],
        kit_commit=ctx["kit_rev"],
        subject_commit=ctx["sut_rev"],
        method_fingerprint=method,
        deployment_id=deployment,
        selection_digest=manifest["selection_digest"],
        selection_key=manifest["selection_key"],
        cache_dir=os.environ.get("MINI8_CACHE_DIR", ""),
    )
    _apply_sut_source_overrides(run_spec_base)

    paths: CanonicalSourcePaths = ctx["paths"]
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "mem_eval_workbench.daily.launch",
        "--exp",
        str(out),
        "--run-store",
        str(out / "runtime/run_store.sqlite3"),
        "--artifact-root",
        str(out / "artifacts"),
        "--run-id",
        identity["run_id"],
        "--attempt-id",
        "1",
        "--method-fingerprint",
        method,
        "--deployment-id",
        deployment,
        "--sampling-config",
        str(target.sampling_config),
        "--selection-manifest",
        str(manifest_path),
        "--memory-config",
        str(memory_config),
        "--workers",
        str(target.workers),
    ]
    for flag, value in (
        ("--longmemeval-data", paths.longmemeval_data),
        ("--locomo-questions", paths.locomo_questions),
        ("--locomo-conversations", paths.locomo_conversations),
        ("--personamem-root", paths.personamem_root),
        ("--beam-parquet", paths.beam_parquet),
        ("--daily-v1-catalog", paths.daily_v1_catalog_root),
    ):
        if value is not None:
            cmd.extend([flag, str(value)])
    if opts.deadline_epoch is not None:
        cmd.extend(["--deadline-epoch", str(opts.deadline_epoch)])
    reused_store_dir = os.getenv("MINI8_REUSED_HISTORY_STORE_DIR", "").strip()
    if reused_store_dir:
        cmd.extend(["--reused-history-store", reused_store_dir])
        run_spec_base["history_store_reuse"] = {"enabled": True, "snapshot_dir": reused_store_dir}
    return cmd, run_spec_base


def _apply_sut_source_overrides(run_spec_base: dict[str, Any]) -> None:
    sut_repo = os.getenv("MINI8_SUT_REPO", "").strip()
    sut_ref = os.getenv("MINI8_SUT_REF", "").strip()
    sut_branch = os.getenv("MINI8_SUT_BRANCH_LABEL", "").strip()
    sut_mr = os.getenv("MINI8_SUT_MR", "").strip()
    non_primary = os.getenv("MINI8_SUT_NON_PRIMARY", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    subj = run_spec_base["subject"]
    if sut_repo:
        subj["repository"] = sut_repo
        subj["sut_repo"] = sut_repo
    if sut_ref:
        subj["ref"] = sut_ref
    if sut_branch:
        subj["sut_branch"] = sut_branch
    if sut_mr:
        subj["sut_mr"] = sut_mr
    if non_primary:
        subj["is_custom_branch"] = True
        subj["is_official_main"] = False
    elif sut_repo or sut_ref:
        subj["is_official_main"] = True


def _coerce_options(
    suite_config: Path | str | None,
    target_id: str | None,
    options: TargetRunOptions | None,
    kwargs: dict[str, Any],
) -> TargetRunOptions:
    if options is not None:
        return replace(
            options,
            suite_config=suite_config if suite_config is not None else options.suite_config,
            target_id=target_id if target_id is not None else options.target_id,
        )
    merged = dict(kwargs)
    if suite_config is not None:
        merged["suite_config"] = suite_config
    if target_id is not None:
        merged["target_id"] = target_id
    return TargetRunOptions(**merged)


def prepare_target(
    out_dir: Path,
    *,
    suite_config: Path | str | None = None,
    target_id: str | None = None,
    options: TargetRunOptions | None = None,
    **kwargs: Any,
) -> int:
    """Freeze selection, materialize memory config, and enqueue canonical jobs without running."""
    opts = _coerce_options(suite_config, target_id, options, kwargs)
    ctx = _prepare_target_context("prepare", out_dir, opts)
    cmd, run_spec_base = _build_identity_and_cmd(ctx, opts)
    commit_run_spec(ctx["out"] / "run-spec.json", run_spec_base)
    subprocess.run(
        [*cmd, "--prepare-only"],
        cwd=ctx["out"],
        env=with_sut_pythonpath(os.environ),
        check=True,
    )
    return 0


def run_target(
    out_dir: Path,
    *,
    suite_config: Path | str | None = None,
    target_id: str | None = None,
    options: TargetRunOptions | None = None,
    **kwargs: Any,
) -> int:
    """Execute one Agent Memory evaluation target and generate its daily report bundle."""
    opts = _coerce_options(suite_config, target_id, options, kwargs)
    ctx = _prepare_target_context("run", out_dir, opts)
    cmd, run_spec_base = _build_identity_and_cmd(ctx, opts)
    return run_with_report(
        cmd,
        ctx["out"],
        ctx["manifest"],
        ctx["target"],
        run_spec_base=run_spec_base,
        hard_deadline_epoch=opts.hard_deadline_epoch,
        time_limit_seconds=opts.time_limit_seconds,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``prepare``, ``run``, and ``fingerprint`` target modes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "run", "fingerprint"))
    parser.add_argument("out", type=Path)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE_CONFIG)
    parser.add_argument("--target", default=None)
    parser.add_argument("--config-group", default=None)
    parser.add_argument("--run-date", default=None)
    parser.add_argument("--deadline-epoch", type=float, default=None)
    parser.add_argument("--hard-deadline-epoch", type=float, default=None)
    parser.add_argument("--time-limit-seconds", type=float, default=None)
    args = parser.parse_args(argv)

    opts = TargetRunOptions(
        suite_config=args.suite_config,
        target_id=args.target,
        config_group=args.config_group,
        run_date=args.run_date,
        deadline_epoch=args.deadline_epoch,
        hard_deadline_epoch=args.hard_deadline_epoch,
        time_limit_seconds=args.time_limit_seconds,
    )
    if args.mode == "fingerprint":
        print(json.dumps(probe_target_fingerprint(args.out, options=opts), ensure_ascii=False))
        return 0
    if args.mode == "prepare":
        return prepare_target(args.out, options=opts)
    return run_target(args.out, options=opts)


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "TargetRunOptions",
    "main",
    "prepare_target",
    "probe_target_fingerprint",
    "run_target",
]
