#!/usr/bin/env python3
"""Materialize and run the frozen canonical multi-dataset evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.control.canonical_launcher import (
    CanonicalLauncher,
    CanonicalSourcePaths,
    build_daily_source_registry,
    canonical_run_identity_from_payload,
    history_subset,
    materialize_daily_selection,
    smoke_selection,
)
from evaluation.control.identity import (
    _method_config_sha256, load_identity, verify_identity_payload,
)
from evaluation.control.jiuwen_config import load_jiuwen_config
from evaluation.control.sut_config import load_evaluator_config, load_sut_config
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.run_store import RunStore


def _read_json(path: str | Path) -> dict:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected JSON object: {path}")
    return payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Canonical evaluation launcher")
    parser.add_argument("--exp", required=True)
    parser.add_argument("--run-store", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--identity-file", required=True)
    parser.add_argument("--sampling-config", required=True)
    parser.add_argument("--selection-manifest", required=True)
    parser.add_argument("--longmemeval-data", type=Path)
    parser.add_argument("--locomo-questions", type=Path)
    parser.add_argument("--locomo-conversations", type=Path)
    parser.add_argument("--personamem-root", type=Path)
    parser.add_argument("--beam-parquet", type=Path)
    parser.add_argument("--memory-config", required=True)
    parser.add_argument("--reuse-result-root", type=Path)
    parser.add_argument("--reuse-run-id")
    parser.add_argument("--sut-config", type=Path)
    parser.add_argument("--evaluator-config", type=Path)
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
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    sampling_path = Path(args.sampling_config).resolve()
    manifest_path = Path(args.selection_manifest).resolve()
    memory_config = Path(args.memory_config).resolve()
    reuse_result_root = (
        args.reuse_result_root.resolve()
        if args.reuse_result_root
        else None
    )
    reuse_run_id = (args.reuse_run_id or "").strip()
    if (reuse_result_root is None) != (not reuse_run_id):
        raise ValueError(
            "--reuse-result-root and --reuse-run-id must be supplied together"
        )
    sut_config_path = args.sut_config.resolve() if args.sut_config else None
    evaluator_config_path = (
        args.evaluator_config.resolve() if args.evaluator_config else None
    )
    if (sut_config_path is None) != (evaluator_config_path is None):
        raise ValueError(
            "--sut-config and --evaluator-config must be supplied together"
        )
    if sut_config_path is not None:
        load_sut_config(sut_config_path)
        load_evaluator_config(evaluator_config_path)
    source_paths = CanonicalSourcePaths(
        longmemeval_data=args.longmemeval_data,
        locomo_questions=args.locomo_questions,
        locomo_conversations=args.locomo_conversations,
        personamem_root=args.personamem_root,
        beam_parquet=args.beam_parquet,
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
    ):
        if path is not None and not path.exists():
            raise FileNotFoundError(f"canonical input does not exist: {path}")

    frozen_manifest = _read_json(manifest_path)
    identity_payload = load_identity(args.identity_file)
    verify_identity_payload(identity_payload, _ROOT)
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
    if sut_config_path is None or load_sut_config(sut_config_path).spec.kind == "jiuwen":
        _config, memory_payload, arm = load_jiuwen_config(memory_config)
        is_reused_arm = arm == "jiuwen-st-rewrite"
        if reuse_result_root is not None and not is_reused_arm:
            raise ValueError(
                "memory store reuse options require jiuwen-st-rewrite"
            )
        if is_reused_arm and reuse_result_root is None:
            raise ValueError(
                "jiuwen-st-rewrite requires --reuse-result-root "
                "and --reuse-run-id"
            )
        if _method_config_sha256(memory_config) != identity_payload["method_manifest"]["memory"]["config_sha256"]:
            raise ValueError("canonical memory config differs from the frozen method config")
        actual_rewrite = memory_payload.get("query_parser", {}).get("default", {}).get("params", {}).get("rewrite_enabled", False)
        if actual_rewrite is not identity_payload["method_manifest"]["protocol"]["parameters"]["query_rewrite_enabled"]:
            raise ValueError("canonical rewrite flag differs from the frozen method")
        os.environ["CANONICAL_FEATURE_ARM"] = arm or "jiuwen"
    else:
        from dataclasses import asdict
        sut = load_sut_config(sut_config_path)
        memory = identity_payload["method_manifest"]["memory"]
        bound_sut = identity_payload["method_manifest"]["protocol"]["parameters"].get("memory_sut")
        if (
            memory["memory_id"] != sut.spec.kind
            or memory["version"] != sut.spec.commit
            or memory["config_sha256"] != sut.spec.semantic_config_sha256
            or bound_sut != asdict(sut.spec)
            or identity_payload["method_manifest"]["protocol"]["parameters"].get("evaluator_config_sha256") != _method_config_sha256(memory_config)
        ):
            raise ValueError("native SUT differs from frozen method identity")
        os.environ["CANONICAL_FEATURE_ARM"] = sut.spec.kind
    sampling_config = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    if not isinstance(sampling_config, dict):
        raise ValueError("sampling config must be a mapping")
    expected_config_hash = str(frozen_manifest.get("config_sha256", ""))
    actual_config_hash = _sha256_file(sampling_path)
    if actual_config_hash != expected_config_hash:
        raise ValueError(
            "sampling config hash differs from frozen manifest: "
            f"expected {expected_config_hash}, got {actual_config_hash}"
        )

    registry = build_daily_source_registry(
        source_paths,
        frozen_manifest["raw_inputs"],
        longmemeval_granularity=frozen_manifest.get("longmemeval_granularity", "turn"),
    )
    selections = materialize_daily_selection(
        sampling_config=sampling_config,
        source_registry=registry,
        frozen_manifest=frozen_manifest,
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
    manifest_sha = _sha256_file(manifest_path)
    os.environ["CANONICAL_MEMORY_CONFIG"] = str(memory_config)
    if sut_config_path is not None:
        os.environ["CANONICAL_SUT_CONFIG"] = str(sut_config_path)
        os.environ["CANONICAL_EVALUATOR_CONFIG"] = str(evaluator_config_path)
    identity = canonical_run_identity_from_payload(
        identity_payload,
        run_id=args.run_id,
        attempt_id=args.attempt_id,
        selection_manifest_sha256=manifest_sha,
    )
    launcher = CanonicalLauncher(
        identity=identity,
        run_store=RunStore(args.run_store),
        artifact_store=ArtifactStore(args.artifact_root),
        experiment_root=Path(args.exp).resolve(),
        selections=selections,
        frozen_manifest_sha256=manifest_sha,
        job_worker_command=(
            sys.executable,
            str(Path(__file__).with_name("canonical_job_worker.py")),
        ),
        workers=args.workers,
        lease_seconds=args.lease_seconds,
        poll_seconds=args.poll_seconds,
        reuse_result_root=reuse_result_root,
        reuse_run_id=reuse_run_id or None,
    )
    if args.prepare_only:
        prepared = launcher.prepare()
        print(
            json.dumps(
                {
                    "run_id": identity.run_id,
                    "prepared": True,
                    "enqueued": prepared.enqueued,
                    "selection_path": prepared.artifacts.selection_path,
                },
                sort_keys=True,
            )
        )
        return 0
    result = launcher.run()
    print(
        json.dumps(
            {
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
            },
            sort_keys=True,
        )
    )
    return 0 if result.complete or args.allow_partial else 1


if __name__ == "__main__":
    raise SystemExit(main())
