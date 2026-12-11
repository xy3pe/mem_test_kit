"""Inspect or apply an audited retry for one failed canonical history or query job."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.specs import ArtifactRef
from mem_eval.common.hashing import sha256_bytes
from mem_eval.engine.launcher import QueryRetryRequest, load_selection_index, retry_failed_query
from mem_eval.engine.lifecycle import FailedAttemptCleanupRequest, MemoryStoreLifecycle
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.backend_clients import open_memory_store_backends

_TERMINAL_RUN_STATUSES = frozenset({"failed", "completed", "cancelled"})


@dataclass(frozen=True)
class HistoryRetryRequest:
    """Validated inputs for auditing and optionally requeuing a failed canonical history."""

    experiment_root: str | Path
    artifact_root: str | Path
    run_store_path: str | Path
    run_id: str
    attempt: str
    history_id: str
    apply: bool


def _selection_ref(artifact_root: Path) -> ArtifactRef:
    target = artifact_root / "canonical/selection.json"
    raw = target.read_bytes()
    return ArtifactRef(
        path="canonical/selection.json",
        sha256=sha256_bytes(raw),
        size=len(raw),
        media_type="application/json",
    )


def _validate_failed_history(
    req: HistoryRetryRequest,
    experiment: Path,
    artifacts: ArtifactStore,
    run_store: RunStore,
) -> tuple[str, int, str, dict[str, Any]]:
    run = run_store.get_run(req.run_id)
    if run is None:
        raise RuntimeError(f"unknown run: {req.run_id}")
    if run.status not in _TERMINAL_RUN_STATUSES:
        raise RuntimeError(f"run must be terminal before retry cleanup, got status={run.status}")

    selection = load_selection_index(artifacts, _selection_ref(artifacts.root))
    history_id = req.history_id.strip()
    history_path = selection.history_paths.get(history_id)
    sample_id = selection.history_sample_ids.get(history_id)
    if history_path is None or sample_id is None:
        raise RuntimeError(f"history not found in frozen selection: {history_id}")

    job_store = EvaluationJobStore(run_store)
    job_id = EvaluationJobStore.job_id(req.run_id, "history_build", history_id)
    jobs = [job for job in job_store.list_jobs(req.run_id) if job.job_id == job_id]
    if len(jobs) != 1 or jobs[0].status != "failed":
        status = jobs[0].status if jobs else "missing"
        raise RuntimeError(f"history job is not failed: {status}")

    outcome_path = experiment / "canonical-worker" / "history_build" / job_id / "outcome.json"
    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
    if outcome.get("status") != "failed":
        raise RuntimeError(f"outcome is not failed: {outcome.get('status')}")
    return history_id, sample_id, job_id, outcome


def retry_failed_history(
    request: HistoryRetryRequest | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Audit a failed canonical history build and optionally clean up and requeue it."""
    if request is not None and overrides:
        raise ValueError("pass either request or keyword overrides, not both")
    req = request if request is not None else HistoryRetryRequest(**overrides)

    experiment = Path(req.experiment_root).resolve()
    artifacts = ArtifactStore(Path(req.artifact_root).resolve())
    run_store = RunStore(Path(req.run_store_path).resolve())
    history_id, sample_id, job_id, outcome = _validate_failed_history(
        req, experiment, artifacts, run_store
    )

    result: dict[str, Any] = {
        "schema_version": 1,
        "applied": False,
        "run_id": req.run_id,
        "attempt": req.attempt,
        "history_id": history_id,
        "sample_id": sample_id,
        "job_id": job_id,
        "failure_class": str(outcome.get("failure_class") or "unknown"),
    }
    if not req.apply:
        return result

    lifecycle = MemoryStoreLifecycle(run_store, artifacts)
    cleanup = lifecycle.cleanup_failed_attempt(
        FailedAttemptCleanupRequest(
            run_id=req.run_id,
            sample_id=sample_id,
            sample_attempt=int(req.attempt),
            outcome_status="failed",
            failure_class=result["failure_class"],
        ),
        backend_factory=open_memory_store_backends,
    )
    failed_cleanup = [item for item in cleanup if not item.get("ok")]
    if failed_cleanup:
        raise RuntimeError(f"failed memory-store cleanup: {failed_cleanup}")

    job_store = EvaluationJobStore(run_store)
    result["requeued_jobs"] = job_store.requeue_failed_history(req.run_id, history_id)
    result["memory_store_cleanup"] = list(cleanup)
    result["applied"] = True
    return result


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for audited canonical job retries."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment-root", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--run-store", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", default="1")
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--history-id")
    selector.add_argument("--query-id")
    parser.add_argument(
        "--judge-recovery-cache",
        nargs=2,
        type=Path,
        metavar=("SOURCE", "ISOLATED"),
        help="verify an isolated cache for a failed LoCoMo Judge",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="apply cleanup and requeue; without this flag only print the plan",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse and validate canonical retry CLI arguments."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.judge_recovery_cache and not args.query_id:
        parser.error("--judge-recovery-cache requires --query-id")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Run audited dry-run or confirmed retry for one failed canonical job."""
    args = parse_args(argv)
    try:
        if args.query_id:
            cache_pair = (
                (args.judge_recovery_cache[0], args.judge_recovery_cache[1])
                if args.judge_recovery_cache
                else None
            )
            result = retry_failed_query(
                QueryRetryRequest(
                    experiment_root=Path(args.experiment_root),
                    artifact_root=Path(args.artifact_root),
                    run_store_path=Path(args.run_store),
                    run_id=args.run_id,
                    query_id=args.query_id,
                    apply=args.confirm,
                    judge_cache_pair=cache_pair,
                )
            )
        else:
            result = retry_failed_history(
                HistoryRetryRequest(
                    experiment_root=Path(args.experiment_root),
                    artifact_root=Path(args.artifact_root),
                    run_store_path=Path(args.run_store),
                    run_id=args.run_id,
                    attempt=args.attempt,
                    history_id=args.history_id,
                    apply=args.confirm,
                )
            )
    except Exception as exc:
        print(f"canonical retry error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


__all__ = [
    "HistoryRetryRequest",
    "QueryRetryRequest",
    "build_parser",
    "main",
    "parse_args",
    "retry_failed_history",
    "retry_failed_query",
]

if __name__ == "__main__":
    raise SystemExit(main())
