"""Run the pinned canonical scheduler with the local daily worker and frozen inputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import yaml
from daily_query import configured_cutoffs
from evaluation.control import canonical_launcher
from evaluation.control.canonical_launcher import (
    CanonicalLauncher,
    CanonicalRunIdentity,
    CanonicalSourcePaths,
    build_daily_source_registry,
    materialize_daily_selection,
)
from evaluation.metrics import evaluation_report
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.run_store import RunStore


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local daily canonical launcher")
    parser.add_argument("--exp", required=True)
    parser.add_argument("--run-store", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--method-fingerprint", required=True)
    parser.add_argument("--deployment-id", required=True)
    parser.add_argument("--sampling-config", required=True)
    parser.add_argument("--selection-manifest", required=True)
    parser.add_argument("--longmemeval-data", type=Path)
    parser.add_argument("--locomo-questions", type=Path)
    parser.add_argument("--locomo-conversations", type=Path)
    parser.add_argument("--personamem-root", type=Path)
    parser.add_argument("--beam-parquet", type=Path)
    parser.add_argument("--daily-v1-catalog", type=Path)
    parser.add_argument("--memory-config", required=True)
    parser.add_argument("--workers", type=int, default=40)
    parser.add_argument("--lease-seconds", type=float, default=43200)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--deadline-epoch", type=float, default=None)
    parser.add_argument("--reused-history-store", type=Path, default=None)
    parser.add_argument("--prepare-only", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    cutoffs = configured_cutoffs()
    evaluation_report.CANONICAL_CUTOFFS = cutoffs
    canonical_launcher.CANONICAL_CUTOFFS = cutoffs

    args = _parse_args(argv)
    root = Path(args.exp).resolve()
    manifest_path = Path(args.selection_manifest)
    manifest = json.loads(manifest_path.read_bytes())
    sampling = Path(args.sampling_config)
    if _sha256_file(sampling) != manifest["config_sha256"]:
        raise ValueError("Sampling file differs from the frozen manifest")
    paths = CanonicalSourcePaths(
        longmemeval_data=args.longmemeval_data,
        locomo_questions=args.locomo_questions,
        locomo_conversations=args.locomo_conversations,
        personamem_root=args.personamem_root,
        beam_parquet=args.beam_parquet,
        daily_v1_catalog_root=args.daily_v1_catalog,
    )
    registry = build_daily_source_registry(
        paths,
        manifest["raw_inputs"],
        longmemeval_granularity=manifest["longmemeval_granularity"],
    )
    selections = materialize_daily_selection(
        sampling_config=yaml.safe_load(sampling.read_text(encoding="utf-8")),
        source_registry=registry,
        frozen_manifest=manifest,
    )
    source = os.getenv("MINI8_RECOVERY_SOURCE", "")
    if source:
        selections = {source: selections[source]}
    histories = set(filter(None, os.getenv("MINI8_RECOVERY_HISTORIES", "").split(",")))
    if histories:
        available = {h.history_id for b in selections.values() for h in b.histories}
        if not histories <= available:
            raise ValueError("Recovery history outside the frozen sample")
        selections = {
            name: replace(
                bundle,
                histories=tuple(
                    h for h in bundle.histories if h.history_id in histories
                ),
                queries=tuple(q for q in bundle.queries if q.history_id in histories),
            )
            for name, bundle in selections.items()
            if any(h.history_id in histories for h in bundle.histories)
        }
    identity = CanonicalRunIdentity(
        run_id=args.run_id,
        attempt_id=args.attempt_id,
        method_fingerprint=args.method_fingerprint,
        deployment_id=args.deployment_id,
    )
    os.environ["CANONICAL_MEMORY_CONFIG"] = str(Path(args.memory_config).resolve())
    should_stop = (
        (lambda deadline=args.deadline_epoch: time.time() >= deadline)
        if args.deadline_epoch is not None
        else None
    )
    services = None
    if not args.prepare_only and os.environ.get("MINI8_ACCESS_MODE") == "mcp":
        from evaluation.control.mcp_services import TaskMemoryServices
        services = TaskMemoryServices(root, Path(args.memory_config), args.workers, Path(__file__).with_name("daily_mcp_host.py"))
    reused_store = args.reused_history_store
    if reused_store is None:
        raw_reused = os.getenv("MINI8_REUSED_HISTORY_STORE_DIR", "").strip()
        if raw_reused:
            reused_store = Path(raw_reused)
    launcher = CanonicalLauncher(
        identity=identity,
        run_store=RunStore(args.run_store),
        artifact_store=ArtifactStore(args.artifact_root),
        experiment_root=root,
        selections=selections,
        frozen_manifest_sha256=_sha256_file(manifest_path),
        job_worker_command=(
            sys.executable,
            "-B",
            str(Path(__file__).with_name("deepseek_worker.py").resolve()),
        ),
        workers=args.workers,
        lease_seconds=args.lease_seconds,
        poll_seconds=args.poll_seconds,
        reused_history_store_dir=reused_store,
        should_stop=should_stop,
        worker_runtime=services.worker if services else None,
    )
    if args.prepare_only:
        print("Prepared", launcher.prepare().enqueued, "jobs")
        return 0
    try:
        result = launcher.run()
    finally:
        if services:
            services.close()
    print(result.report_markdown, flush=True)
    if result.complete:
        return 0
    if args.deadline_epoch is not None and time.time() >= args.deadline_epoch:
        return 3
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
