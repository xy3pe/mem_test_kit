"""Integration tests for Scheduler lease fencing, expiration recovery, and retries."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mem_eval.engine.scheduler import (
    EnqueueOptions,
    Scheduler,
    SchedulerLeaseConflict,
    SchedulerPolicy,
)
from mem_eval.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
HASH = "a" * 64


class SchedulerLeaseTests(unittest.TestCase):
    """Verify idempotent enqueue, lease epoch fencing, recovery, and atomic retry creation."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = RunStore(Path(self.temporary.name) / "run.sqlite3")
        self.store.register_run("run-1", "b" * 64, "deployment", "1", now=NOW)
        self.scheduler = Scheduler(self.store, "run-1")
        self.scheduler.configure(
            SchedulerPolicy(
                max_workers=2,
                queue_limit=10,
                priority=100,
                max_attempts=2,
                now=NOW,
            )
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_duplicate_enqueue_is_idempotent(self) -> None:
        options = EnqueueOptions(tail_sample_ids=(8,), now=NOW)
        first = self.scheduler.enqueue((7, 8), payload_sha256=HASH, options=options)
        second = self.scheduler.enqueue((7, 8), payload_sha256=HASH, options=options)
        self.assertEqual(first.created, 2)
        self.assertEqual(second.created, 0)
        jobs = self.scheduler.jobs()
        self.assertEqual(len(jobs), 2)
        self.assertEqual([job.sample_id for job in jobs if job.priority == 100], [7])
        self.assertEqual([job.sample_id for job in jobs if job.priority < 100], [8])

    def test_claim_capacity_and_stale_lease_are_fenced(self) -> None:
        self.scheduler.enqueue((7, 8), payload_sha256=HASH, options=EnqueueOptions(now=NOW))
        first = self.scheduler.claim("worker-1", lease_seconds=5, now=NOW)
        second = self.scheduler.claim("worker-2", lease_seconds=5, now=NOW)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        if first is None:
            self.fail("expected first claimed job")
        self.assertIsNone(self.scheduler.claim("worker-3", lease_seconds=5, now=NOW))
        with self.assertRaises(SchedulerLeaseConflict):
            self.scheduler.finish(
                first,
                status="succeeded",
                now=NOW + timedelta(seconds=6),
            )
        recovered = self.scheduler.recover_expired(now=NOW + timedelta(seconds=6))
        self.assertEqual(recovered, 2)
        with self.assertRaises(SchedulerLeaseConflict):
            self.scheduler.finish(
                first,
                status="succeeded",
                now=NOW + timedelta(seconds=6),
            )

    def test_expired_job_is_claimed_again_with_new_epoch(self) -> None:
        self.scheduler.enqueue((7,), payload_sha256=HASH, options=EnqueueOptions(now=NOW))
        first = self.scheduler.claim("worker-1", lease_seconds=1, now=NOW)
        second = self.scheduler.claim(
            "worker-2",
            lease_seconds=10,
            now=NOW + timedelta(seconds=2),
        )
        if first is None or second is None:
            self.fail("expected claimed jobs")
        self.assertEqual(second.job_id, first.job_id)
        self.assertEqual(second.lease_epoch, first.lease_epoch + 1)
        with self.assertRaises(SchedulerLeaseConflict):
            self.scheduler.finish(
                first,
                status="succeeded",
                now=NOW + timedelta(seconds=2),
            )
        finished = self.scheduler.finish(
            second,
            status="succeeded",
            now=NOW + timedelta(seconds=3),
        )
        self.assertEqual(finished.status, "succeeded")

    def test_failed_job_creates_next_attempt_atomically(self) -> None:
        self.scheduler.enqueue((7,), payload_sha256=HASH, options=EnqueueOptions(now=NOW))
        first = self.scheduler.claim("worker-1", lease_seconds=30, now=NOW)
        if first is None:
            self.fail("expected first claimed job")
        result = self.scheduler.finish(
            first,
            status="failed",
            failure_class="provider_error",
            now=NOW + timedelta(seconds=1),
        )
        self.assertEqual(result.status, "failed")
        self.assertIsNotNone(result.retry_job_id)
        jobs = self.scheduler.jobs()
        self.assertEqual(
            [(job.sample_attempt, job.status) for job in jobs],
            [(1, "failed"), (2, "queued")],
        )
        second = self.scheduler.claim(
            "worker-2",
            lease_seconds=30,
            now=NOW + timedelta(seconds=2),
        )
        if second is None:
            self.fail("expected second claimed job")
        self.assertEqual(second.sample_attempt, 2)
        final = self.scheduler.finish(
            second,
            status="succeeded",
            now=NOW + timedelta(seconds=3),
        )
        self.assertIsNone(final.retry_job_id)
        self.assertEqual(len(self.scheduler.jobs()), 2)


if __name__ == "__main__":
    unittest.main()
