"""Integration tests for SchedulerWorkerPool lifecycle and error handling."""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path

from mem_eval.engine.scheduler import (
    EnqueueOptions,
    Scheduler,
    SchedulerPolicy,
    SchedulerWorkerPool,
    WorkerOutcome,
    WorkerPoolConfig,
)
from mem_eval.storage.run_store import RunStore, SchedulerJob

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
HASH = "a" * 64


class SchedulerWorkerPoolTests(unittest.TestCase):
    """Verify worker pool draining, exception capture, and pause handling."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = RunStore(Path(self.temporary.name) / "run.sqlite3")
        self.store.register_run("run-1", "b" * 64, "deployment", "1", now=NOW)
        self.scheduler = Scheduler(self.store, "run-1")
        self.scheduler.configure(
            SchedulerPolicy(
                max_workers=1,
                queue_limit=10,
                priority=100,
                max_attempts=1,
                now=NOW,
            )
        )
        self.scheduler.enqueue((7,), payload_sha256=HASH, options=EnqueueOptions(now=NOW))

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_success_is_finished_once_and_scheduler_drains(self) -> None:
        seen: list[str] = []

        def execute(job: SchedulerJob) -> WorkerOutcome:
            seen.append(job.job_id)
            return WorkerOutcome(status="succeeded")

        result = SchedulerWorkerPool(
            self.scheduler,
            execute,
            WorkerPoolConfig(workers=1, lease_seconds=30, poll_seconds=0.01),
        ).run()

        self.assertEqual(result.claimed, 1)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(seen, [self.scheduler.jobs()[0].job_id])
        self.assertEqual(self.scheduler.status().state, "draining")
        self.assertTrue(self.scheduler.status().terminal)
        self.assertEqual(self.store.list_tasks("run-1")[0].status, "succeeded")

    def test_executor_exception_records_one_failed_terminal(self) -> None:
        def execute(job: SchedulerJob) -> WorkerOutcome:
            if job.job_id:
                raise RuntimeError("worker crashed")
            return WorkerOutcome(status="failed")

        result = SchedulerWorkerPool(
            self.scheduler,
            execute,
            WorkerPoolConfig(workers=1, lease_seconds=30, poll_seconds=0.01),
        ).run()

        jobs = self.scheduler.jobs()
        self.assertEqual(result.failed, 1)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].status, "failed")
        self.assertEqual(self.store.list_tasks("run-1")[0].status, "failed")

    def test_pause_keeps_queued_job_and_pool_stops_without_terminal(self) -> None:
        self.scheduler.pause(now=NOW)
        pool = SchedulerWorkerPool(
            self.scheduler,
            lambda _job: WorkerOutcome(status="succeeded"),
            WorkerPoolConfig(workers=1, lease_seconds=30, poll_seconds=0.01),
        )
        time.sleep(0.05)
        pool.stop()
        result = pool.run()

        self.assertEqual(result.claimed, 0)
        self.assertEqual(self.scheduler.status().state, "paused")
        self.assertEqual(self.scheduler.status().queued, 1)
        self.assertFalse(self.scheduler.status().terminal)


if __name__ == "__main__":
    unittest.main()
