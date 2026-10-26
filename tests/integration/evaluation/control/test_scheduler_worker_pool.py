import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from template.evaluation.control.scheduler import (
    Scheduler,
    SchedulerWorkerPool,
    WorkerOutcome,
)
from template.evaluation.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=timezone.utc)
HASH = "a" * 64


class SchedulerWorkerPoolTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = RunStore(Path(self.temporary.name) / "run.sqlite3")
        self.store.register_run(
            "run-1", "b" * 64, "deployment", "1", now=NOW
        )
        self.scheduler = Scheduler(self.store, "run-1")
        self.scheduler.configure(
            max_workers=1,
            queue_limit=10,
            priority=100,
            max_attempts=1,
            now=NOW,
        )
        self.scheduler.enqueue((7,), payload_sha256=HASH, now=NOW)

    def tearDown(self):
        self.temporary.cleanup()

    def test_success_is_finished_once_and_scheduler_drains(self):
        seen = []

        def execute(job):
            seen.append(job.job_id)
            return WorkerOutcome(status="succeeded")

        result = SchedulerWorkerPool(
            self.scheduler,
            execute,
            workers=1,
            lease_seconds=30,
            poll_seconds=0.01,
        ).run()

        self.assertEqual(result.claimed, 1)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(seen, [self.scheduler.jobs()[0].job_id])
        self.assertEqual(self.scheduler.status().state, "draining")
        self.assertTrue(self.scheduler.status().terminal)
        self.assertEqual(self.store.list_tasks("run-1")[0].status, "succeeded")

    def test_executor_exception_records_one_failed_terminal(self):
        def execute(_job):
            raise RuntimeError("worker crashed")

        result = SchedulerWorkerPool(
            self.scheduler,
            execute,
            workers=1,
            lease_seconds=30,
            poll_seconds=0.01,
        ).run()

        jobs = self.scheduler.jobs()
        self.assertEqual(result.failed, 1)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].status, "failed")
        self.assertEqual(self.store.list_tasks("run-1")[0].status, "failed")

    def test_pause_keeps_queued_job_and_pool_stops_without_terminal(self):
        self.scheduler.pause(now=NOW)
        pool = SchedulerWorkerPool(
            self.scheduler,
            lambda _job: WorkerOutcome(status="succeeded"),
            workers=1,
            lease_seconds=30,
            poll_seconds=0.01,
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
