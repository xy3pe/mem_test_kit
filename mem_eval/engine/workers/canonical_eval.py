"""Materialize and run the frozen canonical multi-dataset evaluation."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.contracts.benchmark import SelectedBenchmarkBundle
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.identity import load_identity, method_config_sha256, verify_identity_payload
from mem_eval.engine.jiuwen_config import load_jiuwen_config
from mem_eval.engine.launcher import (
    CanonicalLauncher,
    CanonicalLauncherConfig,
    CanonicalSourcePaths,
    build_daily_source_registry,
    canonical_run_identity_from_payload,
    history_subset,
    materialize_daily_selection,
    smoke_selection,
)
from mem_eval.engine.sut_config import load_evaluator_config, load_sut_config
from mem_eval.engine.workers.canonical_io import read_json
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore

DEFAULT_WORKER_MODULE = "mem_eval.engine.workers.canonical_worker"


@dataclass(frozen=True)
class _ResolvedEvalInputs:
    sampling_path: Path
    manifest_path: Path
    memory_config: Path
    reuse_result_root: Path | None
    reuse_run_id: str
    sut_config_path: Path | None
    evaluator_config_path: Path | None
    source_paths: CanonicalSourcePaths
    deployment_root: Path


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the canonical evaluation launcher."""
    parser = argparse.ArgumentParser(description="Canonical evaluation launcher")
    for flag in (
        "--exp",
        "--run-store",
        "--artifact-root",
        "--run-id",
        "--attempt-id",
        "--identity-file",
        "--sampling-config",
        "--selection-manifest",
        "--memory-config",
    ):
        parser.add_argument(flag, required=True)
    for flag in (
        "--longmemeval-data",
        "--locomo-questions",
        "--locomo-conversations",
        "--personamem-root",
        "--beam-parquet",
        "--daily-v1-catalog",
        "--reuse-result-root",
        "--sut-config",
        "--evaluator-config",
        "--deployment-root",
    ):
        parser.add_argument(flag, type=Path)
    parser.add_argument("--reuse-run-id")
    parser.add_argument("--worker-module", default=DEFAULT_WORKER_MODULE)
    parser.add_argument("--workers", type=int, default=40)
    parser.add_argument("--lease-seconds", type=float, default=43200)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--smoke-history-events", type=int, default=0)
    parser.add_argument("--smoke-queries", type=int, default=0)
    parser.add_argument("--smoke-source-id", default="longmemeval")
    parser.add_argument("--smoke-query-id")
    parser.add_argument(
        "--history-id",
        action="append",
        default=[],
        help="restrict a recovery run to frozen histories",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse canonical evaluation CLI arguments."""
    return build_parser().parse_args(argv)


def _resolve_inputs(args: argparse.Namespace) -> _ResolvedEvalInputs:
    sampling_path = Path(args.sampling_config).resolve()
    manifest_path = Path(args.selection_manifest).resolve()
    memory_config = Path(args.memory_config).resolve()
    reuse_result_root = args.reuse_result_root.resolve() if args.reuse_result_root else None
    reuse_run_id = (args.reuse_run_id or "").strip()
    if (reuse_result_root is None) != (not reuse_run_id):
        raise ValueError("--reuse-result-root and --reuse-run-id must be supplied together")
    sut_config_path = args.sut_config.resolve() if args.sut_config else None
    evaluator_config_path = args.evaluator_config.resolve() if args.evaluator_config else None
    if (sut_config_path is None) != (evaluator_config_path is None):
        raise ValueError("--sut-config and --evaluator-config must be supplied together")
    if sut_config_path is not None and evaluator_config_path is not None:
        load_sut_config(sut_config_path)
        load_evaluator_config(evaluator_config_path)
    source_paths = CanonicalSourcePaths(
        longmemeval_data=args.longmemeval_data,
        locomo_questions=args.locomo_questions,
        locomo_conversations=args.locomo_conversations,
        personamem_root=args.personamem_root,
        beam_parquet=args.beam_parquet,
        daily_v1_catalog_root=getattr(args, "daily_v1_catalog", None),
    )
    deployment_root = (
        args.deployment_root.resolve()
        if getattr(args, "deployment_root", None)
        else Path(__file__).resolve().parents[3]
    )
    for path in (
        sampling_path,
        manifest_path,
        memory_config,
        sut_config_path,
        evaluator_config_path,
        reuse_result_root,
        source_paths.longmemeval_data,
        source_paths.locomo_questions,
        source_paths.locomo_conversations,
        source_paths.personamem_root,
        source_paths.beam_parquet,
        source_paths.daily_v1_catalog_root,
    ):
        if path is not None and not path.exists():
            raise FileNotFoundError(f"canonical input does not exist: {path}")
    return _ResolvedEvalInputs(
        sampling_path=sampling_path,
        manifest_path=manifest_path,
        memory_config=memory_config,
        reuse_result_root=reuse_result_root,
        reuse_run_id=reuse_run_id,
        sut_config_path=sut_config_path,
        evaluator_config_path=evaluator_config_path,
        source_paths=source_paths,
        deployment_root=deployment_root,
    )


def _verify_jiuwen_identity(
    memory_config: Path, reuse_result_root: Path | None, identity_payload: Mapping[str, Any]
) -> None:
    _config, memory_payload, arm = load_jiuwen_config(memory_config)
    is_reused_arm = arm == "jiuwen-st-rewrite"
    if reuse_result_root is not None and not is_reused_arm:
        raise ValueError("memory store reuse options require jiuwen-st-rewrite")
    if is_reused_arm and reuse_result_root is None:
        raise ValueError("jiuwen-st-rewrite requires --reuse-result-root and --reuse-run-id")
    if (
        method_config_sha256(memory_config)
        != identity_payload["method_manifest"]["memory"]["config_sha256"]
    ):
        raise ValueError("canonical memory config differs from the frozen method config")
    parser_params = memory_payload.get("query_parser", {}).get("default", {}).get("params", {})
    expected_rewrite = identity_payload["method_manifest"]["protocol"]["parameters"][
        "query_rewrite_enabled"
    ]
    if parser_params.get("rewrite_enabled", False) is not expected_rewrite:
        raise ValueError("canonical rewrite flag differs from the frozen method")
    os.environ["CANONICAL_FEATURE_ARM"] = arm or "jiuwen"


def _verify_native_sut_identity(
    sut_config_path: Path, memory_config: Path, identity_payload: Mapping[str, Any]
) -> None:
    sut = load_sut_config(sut_config_path)
    memory = identity_payload["method_manifest"]["memory"]
    protocol_params = identity_payload["method_manifest"]["protocol"]["parameters"]
    memory_matches = (
        memory["memory_id"] == sut.spec.kind
        and memory["version"] == sut.spec.commit
        and memory["config_sha256"] == sut.spec.semantic_config_sha256
    )
    protocol_matches = protocol_params.get("memory_sut") == asdict(sut.spec) and (
        protocol_params.get("evaluator_config_sha256") == method_config_sha256(memory_config)
    )
    if not memory_matches or not protocol_matches:
        raise ValueError("native SUT differs from frozen method identity")
    os.environ["CANONICAL_FEATURE_ARM"] = sut.spec.kind


def _verify_and_bind_identity(
    identity_file: str | Path, inputs: _ResolvedEvalInputs
) -> dict[str, Any]:
    identity_payload = load_identity(identity_file)
    verify_identity_payload(identity_payload, inputs.deployment_root)
    release_identity = identity_payload.get("release_identity")
    if not isinstance(release_identity, dict):
        raise ValueError("canonical identity requires release_identity")
    sut_commit = str(release_identity.get("sut_commit_sha", "")).strip()
    if not sut_commit:
        raise ValueError("canonical identity requires a SUT commit")
    deployment_id = str(identity_payload.get("runtime_deployment_id", "")).strip()
    if not deployment_id:
        raise ValueError("canonical identity requires a runtime deployment id")
    os.environ["SUT_COMMIT"] = sut_commit
    os.environ["DEPLOYMENT_ID"] = deployment_id
    is_jiuwen = (
        inputs.sut_config_path is None
        or load_sut_config(inputs.sut_config_path).spec.kind == "jiuwen"
    )
    if is_jiuwen:
        _verify_jiuwen_identity(inputs.memory_config, inputs.reuse_result_root, identity_payload)
    elif inputs.sut_config_path is not None:
        _verify_native_sut_identity(inputs.sut_config_path, inputs.memory_config, identity_payload)
    return identity_payload


def _load_selections(
    inputs: _ResolvedEvalInputs, frozen_manifest: Mapping[str, Any], args: argparse.Namespace
) -> dict[str, SelectedBenchmarkBundle]:
    sampling_config = yaml.safe_load(inputs.sampling_path.read_text(encoding="utf-8"))
    if not isinstance(sampling_config, dict):
        raise ValueError("sampling config must be a mapping")
    expected_hash = str(frozen_manifest.get("config_sha256", ""))
    actual_hash = sha256_file(inputs.sampling_path)
    if actual_hash != expected_hash:
        raise ValueError(
            "sampling config hash differs from frozen manifest: "
            f"expected {expected_hash}, got {actual_hash}"
        )
    registry = build_daily_source_registry(
        inputs.source_paths,
        frozen_manifest["raw_inputs"],
        longmemeval_granularity=frozen_manifest.get("longmemeval_granularity", "turn"),
    )
    selections = materialize_daily_selection(
        sampling_config=sampling_config, source_registry=registry, frozen_manifest=frozen_manifest
    )
    if (args.smoke_history_events == 0) != (args.smoke_queries == 0):
        raise ValueError("--smoke-history-events and --smoke-queries must be set together")
    if args.smoke_query_id and not args.smoke_history_events:
        raise ValueError("--smoke-query-id requires smoke mode")
    if args.history_id and args.smoke_history_events:
        raise ValueError("--history-id cannot be combined with smoke mode")
    if args.history_id:
        selections = history_subset(selections, args.history_id)
    if args.smoke_history_events:
        selections = smoke_selection(
            selections,
            source_id=args.smoke_source_id,
            history_events=args.smoke_history_events,
            queries=args.smoke_queries,
            query_id=args.smoke_query_id,
        )
    return selections


def run_canonical_eval(args: argparse.Namespace) -> int:
    """Validate inputs, prepare/run the canonical launcher, and print summary JSON."""
    inputs = _resolve_inputs(args)
    frozen_manifest = read_json(inputs.manifest_path)
    identity_payload = _verify_and_bind_identity(args.identity_file, inputs)
    selections = _load_selections(inputs, frozen_manifest, args)
    manifest_sha = sha256_file(inputs.manifest_path)
    os.environ["CANONICAL_MEMORY_CONFIG"] = str(inputs.memory_config)
    if inputs.sut_config_path is not None and inputs.evaluator_config_path is not None:
        os.environ["CANONICAL_SUT_CONFIG"] = str(inputs.sut_config_path)
        os.environ["CANONICAL_EVALUATOR_CONFIG"] = str(inputs.evaluator_config_path)

    identity = canonical_run_identity_from_payload(
        identity_payload,
        run_id=args.run_id,
        attempt_id=args.attempt_id,
        selection_manifest_sha256=manifest_sha,
    )
    worker_module = str(getattr(args, "worker_module", "") or DEFAULT_WORKER_MODULE)
    launcher = CanonicalLauncher(
        CanonicalLauncherConfig(
            identity=identity,
            run_store=RunStore(args.run_store),
            artifact_store=ArtifactStore(args.artifact_root),
            experiment_root=Path(args.exp).resolve(),
            selections=selections,
            frozen_manifest_sha256=manifest_sha,
            job_worker_command=(sys.executable, "-m", worker_module),
            workers=args.workers,
            lease_seconds=args.lease_seconds,
            poll_seconds=args.poll_seconds,
            reuse_result_root=inputs.reuse_result_root,
            reuse_run_id=inputs.reuse_run_id or None,
        )
    )
    if args.prepare_only:
        prepared = launcher.prepare()
        summary = {
            "run_id": identity.run_id,
            "prepared": True,
            "enqueued": prepared.enqueued,
            "selection_path": prepared.artifacts.selection_path,
        }
        print(json.dumps(summary, sort_keys=True))
        return 0
    result = launcher.run()
    summary = {
        "run_id": identity.run_id,
        "complete": result.complete,
        "jobs": {
            "claimed": result.jobs.claimed,
            "succeeded": result.jobs.succeeded,
            "failed": result.jobs.failed,
            "blocked": result.jobs.blocked,
            "errors": result.jobs.errors,
        },
        "queued": result.snapshot.queued,
        "running": result.snapshot.running,
        "report_json": result.report_json,
        "report_markdown": result.report_markdown,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0 if result.complete or args.allow_partial else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and run canonical multi-dataset evaluation."""
    return run_canonical_eval(parse_args(argv))


__all__ = ["DEFAULT_WORKER_MODULE", "build_parser", "main", "parse_args", "run_canonical_eval"]

if __name__ == "__main__":
    raise SystemExit(main())
