"""Run the canonical scheduler with the local daily worker and frozen inputs."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import yaml

from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher import (
    CanonicalLauncher,
    CanonicalLauncherConfig,
    CanonicalRunIdentity,
    CanonicalSourcePaths,
    build_daily_source_registry,
    materialize_daily_selection,
)
from mem_eval.metrics import evaluation_report
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval_workbench.daily.daily_query import configured_cutoffs
from mem_eval_workbench.mcp.services import TaskMemoryServices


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


def _apply_recovery_filters(selections: dict[str, object]) -> dict[str, object]:
    source = os.getenv("MINI8_RECOVERY_SOURCE", "").strip()
    if source:
        selections = {source: selections[source]}
    histories = set(filter(None, os.getenv("MINI8_RECOVERY_HISTORIES", "").split(",")))
    if not histories:
        return selections
    available = {h.history_id for bundle in selections.values() for h in bundle.histories}  # type: ignore[attr-defined]
    if not histories <= available:
        raise ValueError("Recovery history outside the frozen sample")
    return {
        name: replace(
            bundle,
            histories=tuple(h for h in bundle.histories if h.history_id in histories),  # type: ignore[attr-defined]
            queries=tuple(q for q in bundle.queries if q.history_id in histories),  # type: ignore[attr-defined]
        )
        for name, bundle in selections.items()
        if any(h.history_id in histories for h in bundle.histories)  # type: ignore[attr-defined]
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for canonical scheduler preparation and execution."""
    cutoffs = configured_cutoffs()
    evaluation_report.CANONICAL_CUTOFFS = cutoffs

    args = _parse_args(argv)
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    logging.getLogger("mem_eval.engine.launcher").setLevel(logging.INFO)
    root = Path(args.exp).resolve()
    manifest_path = Path(args.selection_manifest)
    manifest = json.loads(manifest_path.read_bytes())
    sampling = Path(args.sampling_config)
    if sha256_file(sampling) != manifest["config_sha256"]:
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
    selections = _apply_recovery_filters(selections)  # type: ignore[assignment]
    identity = CanonicalRunIdentity(
        run_id=args.run_id,
        attempt_id=args.attempt_id,
        method_fingerprint=args.method_fingerprint,
        deployment_id=args.deployment_id,
    )
    os.environ["CANONICAL_MEMORY_CONFIG"] = str(Path(args.memory_config).resolve())
    deadline_epoch = args.deadline_epoch
    should_stop = (lambda: time.time() >= deadline_epoch) if deadline_epoch is not None else None
    services = None
    if not args.prepare_only and os.environ.get("MINI8_ACCESS_MODE") == "mcp":
        services = TaskMemoryServices(root, Path(args.memory_config), args.workers)
    reused_store = args.reused_history_store
    if reused_store is None:
        raw_reused = os.getenv("MINI8_REUSED_HISTORY_STORE_DIR", "").strip()
        if raw_reused:
            reused_store = Path(raw_reused)

    launcher = CanonicalLauncher(
        CanonicalLauncherConfig(
            identity=identity,
            run_store=RunStore(args.run_store),
            artifact_store=ArtifactStore(args.artifact_root),
            experiment_root=root,
            selections=selections,
            frozen_manifest_sha256=sha256_file(manifest_path),
            job_worker_command=(
                sys.executable,
                "-B",
                "-m",
                "mem_eval_workbench.daily.deepseek_worker",
            ),
            workers=args.workers,
            lease_seconds=args.lease_seconds,
            poll_seconds=args.poll_seconds,
            reused_history_store_dir=reused_store,
            should_stop=should_stop,
            worker_runtime=services.worker if services else None,
            cutoffs=cutoffs,
        )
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
    if deadline_epoch is not None and time.time() >= deadline_epoch:
        return 3
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["main"]
