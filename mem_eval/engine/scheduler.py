"""Persistent sample-attempt scheduler backed by the run's SQLite store."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from mem_eval.storage.run_store import (
    RunSchedule,
    RunStore,
    SchedulerJob,
    SchedulerLeaseConflict,
    SchedulerQueueFull,
    SchedulerSnapshot,
    SchedulerStateConflict,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SchedulerPolicy:
    """Configuration limits for one persistent run schedule."""

    max_workers: int
    queue_limit: int
    priority: int = 0
    max_attempts: int = 1
    now: datetime | str | None = None


@dataclass(frozen=True)
class EnqueueOptions:
    """Optional parameters when enqueueing sample jobs."""

    tail_sample_ids: tuple[int, ...] = ()
    kind: str = "longmemeval.sample"
    now: datetime | str | None = None


@dataclass(frozen=True)
class EnqueueResult:
    """Count of newly created scheduler jobs."""

    created: int


@dataclass(frozen=True)
class FinishResult:
    """Terminal state of one finished scheduler job and optional retry job id."""

    job_id: str
    run_id: str
    sample_id: int
    sample_attempt: int
    kind: str
    status: str
    failure_class: str
    retry_job_id: str | None


@dataclass(frozen=True)
class WorkerOutcome:
    """Outcome reported by a scheduler worker callback."""

    status: str
    failure_class: str = ""


@dataclass(frozen=True)
class WorkerPoolConfig:
    """Runtime concurrency and lease settings for ``SchedulerWorkerPool``."""

    workers: int
    lease_seconds: float
    poll_seconds: float = 1.0


@dataclass(frozen=True)
class WorkerPoolResult:
    """Summary counters produced by a completed worker pool run."""

    claimed: int
    succeeded: int
    failed: int
    blocked: int
    lease_conflicts: int


class Scheduler:
    """Thin control API over the transactional scheduler projection."""

    def __init__(self, store: RunStore, run_id: str) -> None:
        self.store = store
        self.run_id = run_id

    def configure(self, policy: SchedulerPolicy) -> RunSchedule:
        """Persist or update scheduler concurrency and retry policy."""
        return self.store.configure_schedule(
            self.run_id,
            max_workers=policy.max_workers,
            queue_limit=policy.queue_limit,
            priority=policy.priority,
            max_attempts=policy.max_attempts,
            now=policy.now,
        )

    def enqueue(
        self,
        sample_ids: tuple[int, ...],
        *,
        payload_sha256: str | Mapping[int, str],
        options: EnqueueOptions | None = None,
    ) -> EnqueueResult:
        """Enqueue one or more sample jobs idempotently."""
        resolved = options or EnqueueOptions()
        created = self.store.enqueue_scheduler_jobs(
            self.run_id,
            sample_ids,
            payload_sha256=payload_sha256,
            tail_sample_ids=frozenset(resolved.tail_sample_ids),
            kind=resolved.kind,
            now=resolved.now,
        )
        return EnqueueResult(created=created)

    def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob | None:
        """Claim the highest-priority ready job with a fenced lease."""
        return self.store.claim_scheduler_job(
            self.run_id,
            worker_id,
            lease_seconds,
            now=now,
        )

    def renew(
        self,
        job: SchedulerJob,
        *,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob:
        """Extend the lease for an actively running job."""
        return self.store.renew_scheduler_job(
            job,
            lease_seconds,
            now=now,
        )

    def finish(
        self,
        job: SchedulerJob,
        *,
        status: str,
        failure_class: str = "",
        now: datetime | str | None = None,
    ) -> FinishResult:
        """Finalize a running job and schedule a retry when eligible."""
        finished, retry_job_id = self.store.finish_scheduler_job(
            job,
            status,
            failure_class=failure_class,
            now=now,
        )
        return FinishResult(
            job_id=finished.job_id,
            run_id=finished.run_id,
            sample_id=finished.sample_id,
            sample_attempt=finished.sample_attempt,
            kind=finished.kind,
            status=finished.status,
            failure_class=failure_class,
            retry_job_id=retry_job_id,
        )

    def recover_expired(self, *, now: datetime | str | None = None) -> int:
        """Return expired running jobs back to queued state."""
        return self.store.recover_expired_scheduler_jobs(self.run_id, now=now)

    def pause(self, *, now: datetime | str | None = None) -> RunSchedule:
        return self.store.set_scheduler_state(self.run_id, "paused", now=now)

    def drain(self, *, now: datetime | str | None = None) -> RunSchedule:
        return self.store.set_scheduler_state(self.run_id, "draining", now=now)

    def cancel(self, *, now: datetime | str | None = None) -> RunSchedule:
        return self.store.set_scheduler_state(self.run_id, "cancelled", now=now)

    def resume(self, *, now: datetime | str | None = None) -> RunSchedule:
        return self.store.set_scheduler_state(self.run_id, "running", now=now)

    def status(self) -> SchedulerSnapshot:
        return self.store.scheduler_snapshot(self.run_id)

    def jobs(self, status: str | None = None) -> tuple[SchedulerJob, ...]:
        return self.store.list_scheduler_jobs(self.run_id, status)


class SchedulerWorkerPool:
    """Run a bounded set of worker threads against one persistent scheduler."""

    def __init__(
        self,
        scheduler: Scheduler,
        execute: Callable[[SchedulerJob], WorkerOutcome],
        config: WorkerPoolConfig,
    ) -> None:
        if config.workers <= 0 or config.lease_seconds <= 0 or config.poll_seconds <= 0:
            raise ValueError("worker count, lease, and poll interval must be positive")
        self.scheduler = scheduler
        self.execute = execute
        self.workers = config.workers
        self.lease_seconds = config.lease_seconds
        self.poll_seconds = config.poll_seconds
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._claimed = 0
        self._succeeded = 0
        self._failed = 0
        self._blocked = 0
        self._lease_conflicts = 0

    def _record(self, outcome: WorkerOutcome) -> None:
        with self._lock:
            self._claimed += 1
            if outcome.status == "succeeded":
                self._succeeded += 1
            elif outcome.status == "blocked":
                self._blocked += 1
            else:
                self._failed += 1

    def _should_exit_idle(self) -> bool:
        snapshot = self.scheduler.status()
        if snapshot.running == 0 and snapshot.queued == 0:
            return True
        return snapshot.state in {"draining", "cancelled"} and snapshot.running == 0

    def _execute_with_lease(self, worker_id: str, job: SchedulerJob) -> None:
        renew_stop = threading.Event()
        renewal_error: list[BaseException] = []

        def renew_loop() -> None:
            interval = max(0.1, self.lease_seconds / 3.0)
            while not renew_stop.wait(interval):
                try:
                    self.scheduler.renew(job, lease_seconds=self.lease_seconds)
                except Exception as exc:
                    renewal_error.append(exc)
                    return

        renewal = threading.Thread(
            target=renew_loop,
            name=f"{worker_id}:lease",
            daemon=True,
        )
        renewal.start()
        try:
            outcome = self.execute(job)
            if outcome.status not in {"succeeded", "failed", "blocked"}:
                raise ValueError(f"invalid worker outcome: {outcome.status}")
        except Exception as exc:
            outcome = WorkerOutcome(status="failed", failure_class=exc.__class__.__name__)
            logger.exception("scheduler worker failed for %s", job.job_id)
        finally:
            renew_stop.set()
            renewal.join(timeout=1.0)

        try:
            self.scheduler.finish(
                job,
                status=outcome.status,
                failure_class=outcome.failure_class,
            )
        except SchedulerLeaseConflict:
            with self._lock:
                self._lease_conflicts += 1
            detail = f": {renewal_error[-1]}" if renewal_error else ""
            logger.error("lease conflict while finishing %s%s", job.job_id, detail)
        else:
            self._record(outcome)

    def _run_job(self, worker_index: int) -> None:
        worker_id = f"{self.scheduler.run_id}:worker:{worker_index}:{threading.get_ident()}"
        while not self._stop.is_set():
            job = self.scheduler.claim(worker_id, lease_seconds=self.lease_seconds)
            if job is None:
                if self._should_exit_idle():
                    return
                self._stop.wait(self.poll_seconds)
                continue
            self._execute_with_lease(worker_id, job)

    def run(self) -> WorkerPoolResult:
        """Start worker threads and block until the schedule drains or stops."""
        threads = [
            threading.Thread(
                target=self._run_job,
                args=(index,),
                name=f"{self.scheduler.run_id}:worker:{index}",
                daemon=True,
            )
            for index in range(self.workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        snapshot = self.scheduler.status()
        if snapshot.state == "running" and snapshot.queued == 0 and snapshot.running == 0:
            self.scheduler.drain()
        with self._lock:
            return WorkerPoolResult(
                claimed=self._claimed,
                succeeded=self._succeeded,
                failed=self._failed,
                blocked=self._blocked,
                lease_conflicts=self._lease_conflicts,
            )

    def stop(self) -> None:
        """Signal worker loops to stop after their current job finishes."""
        self._stop.set()


__all__ = [
    "EnqueueOptions",
    "EnqueueResult",
    "FinishResult",
    "Scheduler",
    "SchedulerLeaseConflict",
    "SchedulerPolicy",
    "SchedulerQueueFull",
    "SchedulerStateConflict",
    "SchedulerWorkerPool",
    "WorkerOutcome",
    "WorkerPoolConfig",
    "WorkerPoolResult",
]
