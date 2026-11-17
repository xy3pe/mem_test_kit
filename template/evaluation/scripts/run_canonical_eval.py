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
    CanonicalRunIdentity,
    CanonicalSourcePaths,
    build_daily_source_registry,
    materialize_daily_selection,
    smoke_selection,
)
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
    parser = argparse.ArgumentParser(description="Canonical daily evaluation launcher")
    parser.add_argument("--exp", required=True)
    parser.add_argument("--run-store", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--method-fingerprint", required=True)
    parser.add_argument("--deployment-id", required=True)
    parser.add_argument("--sampling-config", required=True)
    parser.add_argument("--selection-manifest", required=True)
    parser.add_argument("--longmemeval-data", required=True)
    parser.add_argument("--locomo-questions", required=True)
    parser.add_argument("--locomo-conversations", required=True)
    parser.add_argument("--personamem-root", required=True)
    parser.add_argument("--beam-parquet", required=True)
    parser.add_argument("--memory-config", required=True)
    parser.add_argument("--workers", type=int, default=40)
    parser.add_argument("--lease-seconds", type=float, default=43200)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--smoke-history-events", type=int, default=0)
    parser.add_argument("--smoke-queries", type=int, default=0)
    parser.add_argument("--smoke-source-id", default="longmemeval")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    sampling_path = Path(args.sampling_config).resolve()
    manifest_path = Path(args.selection_manifest).resolve()
    memory_config = Path(args.memory_config).resolve()
    source_paths = CanonicalSourcePaths(
        longmemeval_data=Path(args.longmemeval_data).resolve(),
        locomo_questions=Path(args.locomo_questions).resolve(),
        locomo_conversations=Path(args.locomo_conversations).resolve(),
        personamem_root=Path(args.personamem_root).resolve(),
        beam_parquet=Path(args.beam_parquet).resolve(),
    )
    for path in (
        sampling_path,
        manifest_path,
        memory_config,
        source_paths.longmemeval_data,
        source_paths.locomo_questions,
        source_paths.locomo_conversations,
        source_paths.personamem_root,
        source_paths.beam_parquet,
    ):
        if not path.exists():
            raise FileNotFoundError(f"canonical input does not exist: {path}")

    frozen_manifest = _read_json(manifest_path)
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
    )
    selections = materialize_daily_selection(
        sampling_config=sampling_config,
        source_registry=registry,
        frozen_manifest=frozen_manifest,
    )
    if (args.smoke_history_events == 0) != (args.smoke_queries == 0):
        raise ValueError("--smoke-history-events and --smoke-queries must be set together")
    if args.smoke_history_events:
        selections = smoke_selection(
            selections,
            source_id=args.smoke_source_id,
            history_events=args.smoke_history_events,
            queries=args.smoke_queries,
        )
    manifest_sha = _sha256_file(manifest_path)
    os.environ["CANONICAL_MEMORY_CONFIG"] = str(memory_config)
    identity = CanonicalRunIdentity(
        run_id=args.run_id,
        attempt_id=args.attempt_id,
        method_fingerprint=args.method_fingerprint,
        deployment_id=args.deployment_id,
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
