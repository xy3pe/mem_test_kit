#!/usr/bin/env python3
"""Run persistent scheduler jobs as isolated LongMemEval sample attempts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.control.finalize import (
    AttemptUnhealthy,
    FinalizeError,
    build_attempt_manifest,
    check_attempt_health,
    validate_sample_attempt,
)
from evaluation.control.memory_store_lifecycle import MemoryStoreLifecycle
from evaluation.control.memory_store_reuse import memory_store_reuse_request
from evaluation.control.run_status import (
    prepare_completed_sample,
    publish_completed_sample,
)
from evaluation.control.scheduler import (
    Scheduler,
    SchedulerJob,
    SchedulerWorkerPool,
    WorkerOutcome,
)
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.run_store import RunStore
from evaluation.sut.backend_clients import open_memory_store_backends


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


class SampleExecutor:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.exp = Path(args.exp).resolve()
        self.store = RunStore(args.run_store)
        self.artifacts = ArtifactStore(args.artifact_root)
        self.lifecycle = MemoryStoreLifecycle(self.store, self.artifacts)
        self.eval_script = Path(__file__).with_name("run_e2e_eval.py")

    def _attempt_dir(self, job: SchedulerJob) -> Path:
        attempt = self.exp / "samples" / f"s{job.sample_id:03d}" / (
            f"attempt{job.sample_attempt}"
        )
        attempt.mkdir(parents=True, exist_ok=True)
        return attempt

    @staticmethod
    def _backend_names(job: SchedulerJob) -> str:
        raw = f"{job.run_id}:{job.sample_id}:{job.sample_attempt}".encode()
        digest = hashlib.sha256(raw).hexdigest()[:20]
        return f"lme_{digest}"

    def _environment(self, job: SchedulerJob, attempt: Path) -> dict[str, str]:
        env = os.environ.copy()
        name = self._backend_names(job)
        digest = int(hashlib.sha256(name.encode()).hexdigest(), 16)
        redis_host = env.get("REDIS_HOST", "").strip() or "127.0.0.1"
        redis_port = env.get("REDIS_PORT", "6379")
        es_hosts = env.get("ES_HOSTS", "").strip() or env.get("ES_URL", "").strip()
        env.update(
            {
                "REDIS_URL": f"redis://{redis_host}:{redis_port}/{digest % 32}",
                "ES_HOSTS": es_hosts,
                "ES_URL": es_hosts,
                "ES_FULLTEXT_INDEX": f"{name}_l2",
                "ES_FULLTEXT_INDEX_L0": f"{name}_l0",
                "ES_FULLTEXT_INDEX_L1": f"{name}_l1",
                "MEM2_MILVUS_COLLECTION": f"{name}_l2",
                "MEM2_MILVUS_COLLECTION_L0": f"{name}_l0",
                "MEM2_MILVUS_COLLECTION_L1": f"{name}_l1",
                "MEM2_MILVUS_URI": (
                    env.get("MILVUS_LOW", "")
                    if digest % 2 == 0
                    else env.get("MILVUS_HIGH", "")
                ),
                "LME_AUDIT_SAMPLE": (
                    f"s{job.sample_id:03d}/attempt{job.sample_attempt}"
                ),
                "LME_CLIENT_API_AUDIT_PATH": str(attempt / "api_audit.jsonl"),
                "LME_CONTENT_POLICY_INCIDENTS_PATH": str(
                    attempt / "content_policy_incidents.jsonl"
                ),
                "PYTHONPATH": str(_ROOT),
            }
        )
        return env

    def _run_attempt(self, job: SchedulerJob, attempt: Path) -> int:
        command = [
            sys.executable,
            str(self.eval_script),
            "--dataset",
            "longmemeval",
            "--data",
            self.args.data,
            "--samples",
            str(job.sample_id),
            "--granularity",
            "dialogue_turn",
            "--dialogue-turn-max-chars",
            "4096",
            "--recall-top-k",
            "200",
            "--answer-cutoff",
            "50",
            "--answer-cutoffs",
            "50,10,20",
            "--scope-org",
            f"nightly-{job.run_id}",
            "--infer",
            "--concurrency",
            "1",
            "--answer-temperature",
            "0.0",
            "--answer-max-tokens",
            str(self.args.answer_max_tokens),
            "--judge-max-tokens",
            str(self.args.judge_max_tokens),
            "--llm-timeout",
            str(self.args.llm_timeout),
            "--config",
            self.args.config,
            "--json",
            str(attempt / "result.json"),
            "--artifact-dir",
            str(attempt / "artifacts"),
            "--run-store",
            self.args.run_store,
            "--artifact-root",
            self.args.artifact_root,
            "--run-id",
            job.run_id,
            "--sample-id",
            str(job.sample_id),
            "--sample-attempt",
            str(job.sample_attempt),
            "--run-attempt-id",
            self.args.run_attempt_id,
            "--method-fingerprint",
            self.args.method_fingerprint,
            "--deployment-id",
            self.args.deployment_id,
            "--memory-store-manifest",
            str(attempt / "memory_store_manifest.json"),
        ]
        if self.args.memory_store_reuse_result:
            command.extend(
                [
                    "--memory-store-reuse-result",
                    self.args.memory_store_reuse_result,
                    "--memory-store-reuse-run-id",
                    self.args.memory_store_reuse_run_id,
                ]
            )
        timeout = self.args.worker_timeout_seconds or None
        with (attempt / "run.log").open("w", encoding="utf-8") as log:
            try:
                completed = subprocess.run(
                    command,
                    cwd=_ROOT,
                    env=self._environment(job, attempt),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                log.write(
                    f"\nworker timeout after {timeout} seconds\n"
                )
                return 124
        return completed.returncode

    def _cleanup_failed_attempt(
        self, job: SchedulerJob, outcome: WorkerOutcome
    ) -> None:
        try:
            results = self.lifecycle.cleanup_failed_attempt(
                run_id=job.run_id,
                sample_id=job.sample_id,
                sample_attempt=job.sample_attempt,
                outcome_status=outcome.status,
                failure_class=outcome.failure_class,
                backend_factory=open_memory_store_backends,
            )
        except Exception as exc:
            print(
                "failed-attempt memory-store cleanup error: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return
        for result in results:
            if result.get("ok"):
                continue
            print(
                "failed-attempt memory-store cleanup partial failure: "
                f"{result.get('memory_store_id', '')} "
                f"{result.get('backends', result.get('error', ''))}",
                file=sys.stderr,
            )

    def execute(self, job: SchedulerJob) -> WorkerOutcome:
        try:
            outcome = self._execute_attempt(job)
        except BaseException as exc:
            self._cleanup_failed_attempt(
                job,
                WorkerOutcome(
                    status="failed",
                    failure_class=type(exc).__name__,
                ),
            )
            raise
        if outcome.status != "succeeded":
            self._cleanup_failed_attempt(job, outcome)
        return outcome

    def _execute_attempt(self, job: SchedulerJob) -> WorkerOutcome:
        attempt = self._attempt_dir(job)
        rc = self._run_attempt(job, attempt)
        outcome_path = attempt / "worker_outcome.json"
        if rc == 86:
            outcome = WorkerOutcome(
                status="blocked",
                failure_class="content_policy",
            )
            _write_json(
                outcome_path,
                {"status": outcome.status, "failure_class": outcome.failure_class},
            )
            return outcome
        if rc != 0:
            outcome = WorkerOutcome(
                status="failed",
                failure_class=f"sample_exit_{rc}",
            )
            _write_json(
                outcome_path,
                {
                    "status": outcome.status,
                    "failure_class": outcome.failure_class,
                    "return_code": rc,
                },
            )
            return outcome
        try:
            check_attempt_health(
                attempt / "run.log",
                attempt / "retrieval_health.json",
            )
            build_attempt_manifest(attempt)
            validate_sample_attempt(attempt / "result.json", attempt)
            completed = prepare_completed_sample(
                self.store,
                self.artifacts,
                job.run_id,
                job.sample_id,
                job.sample_attempt,
            )
            sample_projection = (
                self.exp / "samples" / f"s{job.sample_id:03d}"
            )
            publish_completed_sample(completed, sample_projection)
        except AttemptUnhealthy:
            outcome = WorkerOutcome(
                status="failed",
                failure_class="retrieval_degraded",
            )
        except FinalizeError as exc:
            outcome = WorkerOutcome(
                status="failed",
                failure_class=type(exc).__name__,
            )
            _write_json(
                outcome_path,
                {
                    "status": outcome.status,
                    "failure_class": outcome.failure_class,
                    "error": str(exc)[:2000],
                },
            )
            return outcome
        except Exception as exc:
            outcome = WorkerOutcome(
                status="failed",
                failure_class=type(exc).__name__,
            )
            _write_json(
                outcome_path,
                {
                    "status": outcome.status,
                    "failure_class": outcome.failure_class,
                    "error": str(exc)[:2000],
                },
            )
            return outcome
        outcome = WorkerOutcome(status="succeeded")
        _write_json(outcome_path, {"status": outcome.status})
        return outcome


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mem2 scheduler worker pool")
    parser.add_argument("--run-store", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--exp", required=True)
    parser.add_argument("--data", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--run-attempt-id", required=True)
    parser.add_argument("--method-fingerprint", required=True)
    parser.add_argument("--deployment-id", required=True)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--lease-seconds", type=float, default=43200)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--answer-max-tokens", type=int, required=True)
    parser.add_argument("--judge-max-tokens", type=int, required=True)
    parser.add_argument("--llm-timeout", type=float, default=1800)
    parser.add_argument("--worker-timeout-seconds", type=float, default=0)
    parser.add_argument(
        "--memory-store-reuse-result",
        default=os.getenv("MEMORY_STORE_REUSE_RESULT"),
    )
    parser.add_argument(
        "--memory-store-reuse-run-id",
        default=os.getenv("MEMORY_STORE_REUSE_RUN_ID"),
    )
    args = parser.parse_args()
    try:
        request = memory_store_reuse_request(
            args.memory_store_reuse_result,
            args.memory_store_reuse_run_id,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if request is not None:
        args.memory_store_reuse_result = str(request.result_root)
        args.memory_store_reuse_run_id = request.source_run_id
    return args


def main() -> int:
    args = _parse_args()
    executor = SampleExecutor(args)
    scheduler = Scheduler(executor.store, args.run_id)
    result = SchedulerWorkerPool(
        scheduler,
        executor.execute,
        workers=args.workers,
        lease_seconds=args.lease_seconds,
        poll_seconds=args.poll_seconds,
    ).run()
    print(json.dumps(result.__dict__, sort_keys=True))
    return 0 if result.failed == 0 and result.lease_conflicts == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
