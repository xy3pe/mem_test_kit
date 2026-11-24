#!/usr/bin/env python3
"""Inspect or apply an audited retry for one failed canonical job."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.control.canonical_launcher import load_selection_index
from evaluation.control.canonical_query_recovery import retry_failed_query
from evaluation.control.memory_store_lifecycle import MemoryStoreLifecycle
from evaluation.contracts.specs import ArtifactRef
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.evaluation_jobs import EvaluationJobStore
from evaluation.storage.run_store import RunStore
from evaluation.sut.backend_clients import open_memory_store_backends


_TERMINAL_RUN_STATUSES = frozenset({"failed", "completed", "cancelled"})


def _selection_ref(artifact_root: Path) -> ArtifactRef:
    target = artifact_root / "canonical/selection.json"
    raw = target.read_bytes()
    return ArtifactRef(
        path="canonical/selection.json",
        sha256=hashlib.sha256(raw).hexdigest(),
        size=len(raw),
        media_type="application/json",
    )


def retry_failed_history(
    *,
    experiment_root: str | Path,
    artifact_root: str | Path,
    run_store_path: str | Path,
    run_id: str,
    attempt: str,
    history_id: str,
    apply: bool,
) -> dict[str, Any]:
    experiment = Path(experiment_root).resolve()
    artifacts = ArtifactStore(Path(artifact_root).resolve())
    run_store = RunStore(Path(run_store_path).resolve())
    run = run_store.get_run(run_id)
    if run is None:
        raise RuntimeError(f"unknown run: {run_id}")
    if run.status not in _TERMINAL_RUN_STATUSES:
        raise RuntimeError(
            f"run must be terminal before retry cleanup, got status={run.status}"
        )

    selection = load_selection_index(artifacts, _selection_ref(artifacts.root))
    history_id = history_id.strip()
    history_path = selection.history_paths.get(history_id)
    sample_id = selection.history_sample_ids.get(history_id)
    if history_path is None or sample_id is None:
        raise RuntimeError(f"history not found in frozen selection: {history_id}")

    job_store = EvaluationJobStore(run_store)
    job_id = EvaluationJobStore.job_id(run_id, "history_build", history_id)
    jobs = [job for job in job_store.list_jobs(run_id) if job.job_id == job_id]
    if len(jobs) != 1 or jobs[0].status != "failed":
        status = jobs[0].status if jobs else "missing"
        raise RuntimeError(f"history job is not failed: {status}")

    outcome_path = (
        experiment
        / "canonical-worker"
        / "history_build"
        / job_id
        / "outcome.json"
    )
    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
    if outcome.get("status") != "failed":
        raise RuntimeError(f"outcome is not failed: {outcome.get('status')}")

    result: dict[str, Any] = {
        "schema_version": 1,
        "applied": False,
        "run_id": run_id,
        "attempt": attempt,
        "history_id": history_id,
        "sample_id": sample_id,
        "job_id": job_id,
        "failure_class": str(outcome.get("failure_class") or "unknown"),
    }
    if not apply:
        return result

    lifecycle = MemoryStoreLifecycle(run_store, artifacts)
    cleanup = lifecycle.cleanup_failed_attempt(
        run_id=run_id,
        sample_id=sample_id,
        sample_attempt=int(attempt),
        outcome_status="failed",
        failure_class=result["failure_class"],
        backend_factory=open_memory_store_backends,
    )
    failed_cleanup = [item for item in cleanup if not item.get("ok")]
    if failed_cleanup:
        raise RuntimeError(f"failed memory-store cleanup: {failed_cleanup}")

    result["requeued_jobs"] = job_store.requeue_failed_history(run_id, history_id)
    result["memory_store_cleanup"] = list(cleanup)
    result["applied"] = True
    return result


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment-root", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--run-store", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", default="1")
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--history-id")
    selector.add_argument("--query-id")
    parser.add_argument("--judge-recovery-cache", nargs=2, type=Path,
                        metavar=("SOURCE", "ISOLATED"),
                        help="verify an isolated cache for a failed LoCoMo Judge")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="apply cleanup and requeue; without this flag only print the plan",
    )
    args = parser.parse_args()
    if args.judge_recovery_cache and not args.query_id:
        parser.error("--judge-recovery-cache requires --query-id")
    return args


def main() -> int:
    args = _parse_args()
    try:
        common = {
            "experiment_root": Path(args.experiment_root),
            "artifact_root": Path(args.artifact_root),
            "run_store_path": Path(args.run_store),
            "run_id": args.run_id,
            "apply": args.confirm,
        }
        if args.query_id:
            result = retry_failed_query(
                **common, query_id=args.query_id,
                judge_cache_pair=tuple(args.judge_recovery_cache) if args.judge_recovery_cache else None,
            )
        else:
            result = retry_failed_history(
                **common, attempt=args.attempt, history_id=args.history_id
            )
    except Exception as exc:
        print(f"canonical retry error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
