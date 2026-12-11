"""Integration tests for Scheduler tail-sample priority ordering."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from mem_eval.engine.scheduler import EnqueueOptions, Scheduler, SchedulerPolicy
from mem_eval.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
HASH = "a" * 64


class SchedulerTailTests(unittest.TestCase):
    """Verify non-tail samples are claimed before tail samples."""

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

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_normal_samples_precede_tail_samples(self) -> None:
        self.scheduler.enqueue(
            (0, 1, 2),
            payload_sha256=HASH,
            options=EnqueueOptions(tail_sample_ids=(1,), now=NOW),
        )
        claimed: list[int] = []
        for index in range(3):
            job = self.scheduler.claim(f"worker-{index}", lease_seconds=30, now=NOW)
            if job is None:
                self.fail("expected claimed job")
            claimed.append(job.sample_id)
            self.scheduler.finish(job, status="succeeded", now=NOW)
        self.assertEqual(claimed, [0, 2, 1])


if __name__ == "__main__":
    unittest.main()
