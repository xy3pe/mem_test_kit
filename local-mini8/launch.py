"""Run the pinned canonical scheduler with the local daily worker and frozen inputs."""

from __future__ import annotations

import json
import os
import sys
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
from evaluation.scripts.run_canonical_eval import _parse_args, _sha256_file
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.run_store import RunStore


def main() -> int:
    cutoffs = configured_cutoffs()
    evaluation_report.CANONICAL_CUTOFFS = cutoffs
    canonical_launcher.CANONICAL_CUTOFFS = cutoffs

    args = _parse_args()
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
    )
    if args.prepare_only:
        print("Prepared", launcher.prepare().enqueued, "jobs")
        return 0
    result = launcher.run()
    print(result.report_markdown, flush=True)
    return 0 if result.complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
