"""Control API for history-build and query-eval dependency jobs."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from mem_eval.common.contracts.benchmark import SelectedBenchmarkBundle
from mem_eval.storage.evaluation_jobs import (
    EvaluationJob,
    EvaluationJobError,
    EvaluationJobSnapshot,
    EvaluationJobStore,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HistoryQueryWorkerOutcome:
    """Outcome reported by a history/query evaluation worker."""

    status: str


@dataclass(frozen=True)
class HistoryQueryPoolConfig:
    """Concurrency, lease, and lifecycle hooks for ``HistoryQueryWorkerPool``."""

    workers: int
    lease_seconds: float
    poll_seconds: float = 0.05
    should_stop: Callable[[], bool] | None = None
    on_job_finished: Callable[[EvaluationJob, str], None] | None = None


@dataclass(frozen=True)
class HistoryQueryWorkerResult:
    """Counters aggregated across all worker threads in a pool run."""

    claimed: int
    succeeded: int
    failed: int
    blocked: int
    errors: int


class HistoryQueryScheduler:
    """Thin scheduling facade over persistent ``history_build`` -> ``query_eval`` DAG jobs."""

    def __init__(self, run_id: str, store: EvaluationJobStore) -> None:
        self.run_id = run_id
        self.store = store

    def enqueue_bundle(
        self,
        bundle: SelectedBenchmarkBundle,
        *,
        now: datetime | str | None = None,
    ) -> int:
        return self.store.enqueue_bundle(self.run_id, bundle, now=now)

    def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> EvaluationJob | None:
        return self.store.claim(self.run_id, worker_id, lease_seconds, now=now)

    def renew(
        self,
        job: EvaluationJob,
        *,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> EvaluationJob:
        return self.store.renew(job, lease_seconds, now=now)

    def finish(
        self,
        job: EvaluationJob,
        *,
        status: str,
        now: datetime | str | None = None,
    ) -> EvaluationJob:
        return self.store.finish(job, status, now=now)

    def recover_expired(self, *, now: datetime | str | None = None) -> int:
        return self.store.recover_expired(self.run_id, now=now)

    def status(self) -> EvaluationJobSnapshot:
        return self.store.snapshot(self.run_id)

    def jobs(self, status: str | None = None) -> tuple[EvaluationJob, ...]:
        return self.store.list_jobs(self.run_id, status)

    def is_history_settled(self, history_id: str) -> bool:
        return self.store.is_history_settled(self.run_id, history_id)


class HistoryQueryWorkerPool:
    """Bounded worker thread pool driving ``HistoryQueryScheduler`` jobs."""

    def __init__(
        self,
        scheduler: HistoryQueryScheduler,
        execute: Callable[[EvaluationJob], HistoryQueryWorkerOutcome | str],
        config: HistoryQueryPoolConfig,
    ) -> None:
        if config.workers <= 0 or config.lease_seconds <= 0 or config.poll_seconds <= 0:
            raise ValueError("workers, lease, and poll interval must be positive")
        self.scheduler = scheduler
        self.execute = execute
        self.workers = config.workers
        self.lease_seconds = config.lease_seconds
        self.poll_seconds = config.poll_seconds
        self.should_stop = config.should_stop
        self.on_job_finished = config.on_job_finished
        self._stop = threading.Event()
        self._ready = threading.Condition()
        self._next_poll = 0.0
        self._lock = threading.Lock()
        self._claimed = 0
        self._succeeded = 0
        self._failed = 0
        self._blocked = 0
        self._errors = 0
        self._failure: Exception | None = None

    def _record(self, status: str) -> None:
        with self._lock:
            self._claimed += 1
            if status == "succeeded":
                self._succeeded += 1
            elif status == "blocked":
                self._blocked += 1
            else:
                self._failed += 1

    def _notify_finished(self, job: EvaluationJob, status: str) -> None:
        if self.on_job_finished is None:
            return
        with suppress(Exception):
            self.on_job_finished(job, status)

    def _execute_job(self, worker_id: str, job: EvaluationJob) -> None:
        renew_stop = threading.Event()
        renewal_error: list[BaseException] = []

        def renew_loop() -> None:
            interval = self.lease_seconds / 3.0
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
            status = outcome if isinstance(outcome, str) else outcome.status
            if status not in {"succeeded", "failed", "blocked"}:
                raise ValueError(f"invalid worker outcome: {status}")
            if renewal_error:
                raise EvaluationJobError("lease renewal failed") from renewal_error[-1]
            self.scheduler.finish(job, status=status)
            self._notify_finished(job, status)
        except EvaluationJobError:
            with self._lock:
                self._errors += 1
            if renewal_error:
                logger.warning(
                    "history/query lease renewal error for %s: %s",
                    job.job_id,
                    renewal_error[-1],
                )
        except Exception:
            with self._lock:
                self._errors += 1
            try:
                self.scheduler.finish(job, status="failed")
            except EvaluationJobError:
                pass
            else:
                self._notify_finished(job, "failed")
        else:
            self._record(status)
        finally:
            renew_stop.set()
            renewal.join(timeout=1.0)

    def _run(self, index: int) -> None:
        try:
            self._drain(index)
        except Exception as exc:
            with self._lock:
                if self._failure is None:
                    self._failure = exc
            self.stop()

    def _drain(self, index: int) -> None:
        worker_id = f"{self.scheduler.run_id}:history-query:{index}:{threading.get_ident()}"
        while not self._stop.is_set():
            if self.should_stop is not None and self.should_stop():
                return
            # SQLite serializes writes. Let just one waiter probe a saturated queue.
            with self._ready:
                delay = self._next_poll - monotonic()
                if delay > 0:
                    self._ready.wait(delay)
                    continue
                if self._stop.is_set():
                    return
                job = self.scheduler.claim(worker_id, lease_seconds=self.lease_seconds)
                if job is None:
                    snapshot = self.scheduler.status()
                    if snapshot.terminal:
                        self._stop.set()
                        self._ready.notify_all()
                        return
                    if not snapshot.running:
                        # A dependency may have finished between claim and snapshot.
                        job = self.scheduler.claim(worker_id, lease_seconds=self.lease_seconds)
                        if job is None and self.scheduler.status() == snapshot:
                            raise EvaluationJobError("queued jobs have no runnable dependencies")
                    if job is None:
                        self._next_poll = monotonic() + self.poll_seconds
                        continue
            try:
                self._execute_job(worker_id, job)
            finally:
                with self._ready:
                    self._next_poll = 0.0
                    self._ready.notify_all()

    def run(self) -> HistoryQueryWorkerResult:
        """Start worker threads and wait for all ready jobs to complete."""
        threads = [
            threading.Thread(
                target=self._run,
                args=(index,),
                name=f"{self.scheduler.run_id}:history-query:{index}",
                daemon=True,
            )
            for index in range(self.workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        with self._lock:
            if self._failure is not None:
                raise self._failure
            return HistoryQueryWorkerResult(
                claimed=self._claimed,
                succeeded=self._succeeded,
                failed=self._failed,
                blocked=self._blocked,
                errors=self._errors,
            )

    def stop(self) -> None:
        """Request workers to exit once their in-flight job completes."""
        self._stop.set()
        with self._ready:
            self._ready.notify_all()


__all__ = [
    "HistoryQueryPoolConfig",
    "HistoryQueryScheduler",
    "HistoryQueryWorkerOutcome",
    "HistoryQueryWorkerPool",
    "HistoryQueryWorkerResult",
]
