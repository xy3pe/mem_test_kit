"""Integration tests for Scheduler queue_limit backpressure enforcement."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from mem_eval.engine.scheduler import (
    EnqueueOptions,
    Scheduler,
    SchedulerPolicy,
    SchedulerQueueFull,
)
from mem_eval.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
HASH = "a" * 64


class SchedulerBackpressureTests(unittest.TestCase):
    """Verify queue_limit counts both queued and running jobs."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = RunStore(Path(self.temporary.name) / "run.sqlite3")
        self.store.register_run("run-1", "b" * 64, "deployment", "1", now=NOW)
        self.scheduler = Scheduler(self.store, "run-1")
        self.scheduler.configure(
            SchedulerPolicy(
                max_workers=1,
                queue_limit=2,
                priority=100,
                max_attempts=1,
                now=NOW,
            )
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_queue_limit_counts_queued_and_running_jobs(self) -> None:
        opts = EnqueueOptions(now=NOW)
        self.scheduler.enqueue((1, 2), payload_sha256=HASH, options=opts)
        with self.assertRaises(SchedulerQueueFull):
            self.scheduler.enqueue((3,), payload_sha256=HASH, options=opts)
        claimed = self.scheduler.claim("worker-1", lease_seconds=30, now=NOW)
        self.assertIsNotNone(claimed)
        if claimed is None:
            self.fail("expected claimed job")
        with self.assertRaises(SchedulerQueueFull):
            self.scheduler.enqueue((3,), payload_sha256=HASH, options=opts)
        self.scheduler.finish(claimed, status="succeeded", now=NOW)
        created = self.scheduler.enqueue((3,), payload_sha256=HASH, options=opts)
        self.assertEqual(created.created, 1)


if __name__ == "__main__":
    unittest.main()
