"""Unified RunStore facade composing Task, Event, Lease, and Schedule repositories."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.events import Event
from mem_eval.common.contracts.specs import ArtifactRef, Lease, StageState
from mem_eval.storage.event_repo import EventRepository
from mem_eval.storage.lease_repo import LeaseRepository
from mem_eval.storage.schedule_repo import EnqueueJobsRequest, ScheduleConfig, ScheduleRepository
from mem_eval.storage.schema import (
    SCHEMA_VERSION,
    LeaseConflict,
    LeaseValidationError,
    ProjectionConflict,
    RunRecord,
    RunSchedule,
    RunStoreError,
    SchedulerJob,
    SchedulerLeaseConflict,
    SchedulerQueueFull,
    SchedulerSnapshot,
    SchedulerStateConflict,
    TaskRecord,
    connect_sqlite,
    init_run_store_schema,
)
from mem_eval.storage.task_repo import RunRegistration, TaskRegistration, TaskRepository


class RunStore:
    """SQLite RunStore facade with append-only events, fenced leases, and scheduler queue."""

    schema_version = SCHEMA_VERSION

    def __init__(self, database_path: str | Path, *, read_only: bool = False) -> None:
        self.database_path = Path(database_path).resolve()
        self._read_only = read_only
        if read_only:
            if not self.database_path.is_file():
                raise RunStoreError(f"read-only RunStore does not exist: {self.database_path}")
        else:
            init_run_store_schema(self.database_path)
        self.tasks = TaskRepository(self.database_path, read_only=read_only)
        self.events = EventRepository(self.database_path, read_only=read_only)
        self.leases = LeaseRepository(self.database_path, read_only=read_only)
        self.schedules = ScheduleRepository(self.database_path, read_only=read_only)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            yield connection

    @staticmethod
    def scheduler_job_id(run_id: str, sample_id: int, sample_attempt: int, kind: str) -> str:
        return ScheduleRepository.scheduler_job_id(run_id, sample_id, sample_attempt, kind)

    @staticmethod
    def _scheduler_event(
        event_type: str,
        run_id: str,
        occurred_at: str,
        payload: Mapping[str, object],
        **ctx_fields: Any,
    ) -> Event:
        return EventRepository.make_control_event(
            event_type, run_id, occurred_at, payload, **ctx_fields
        )

    @staticmethod
    def _insert_event(connection: sqlite3.Connection, event: Event) -> None:
        EventRepository.insert_event(connection, event)

    # -- Runs & Tasks ------------------------------------------------------- #
    def register_run(
        self,
        run_id: str,
        method_fingerprint: str,
        deployment_id: str,
        attempt_id: str,
        **options: Any,
    ) -> RunRecord:
        status = str(options.pop("status", "running"))
        now = options.pop("now", None)
        if options:
            raise RunStoreError(f"unexpected register_run options: {sorted(options)}")
        return self.tasks.register_run(
            RunRegistration(
                run_id=run_id,
                method_fingerprint=method_fingerprint,
                deployment_id=deployment_id,
                attempt_id=attempt_id,
                status=status,
                now=now,
            )
        )

    def set_run_status(self, run_id: str, status: str, now: datetime | str | None = None) -> None:
        self.tasks.set_run_status(run_id, status, now=now)

    def get_run(self, run_id: str) -> RunRecord | None:
        return self.tasks.get_run(run_id)

    def list_runs(self, status: str | None = None) -> tuple[RunRecord, ...]:
        return self.tasks.list_runs(status=status)

    def register_task(
        self,
        task_id: str,
        run_id: str,
        sample_id: int,
        sample_attempt: int,
        **options: Any,
    ) -> TaskRecord:
        kind = str(options.pop("kind"))
        payload_sha256 = str(options.pop("payload_sha256"))
        status = str(options.pop("status", "pending"))
        now = options.pop("now", None)
        if options:
            raise RunStoreError(f"unexpected register_task options: {sorted(options)}")
        return self.tasks.register_task(
            TaskRegistration(
                task_id=task_id,
                run_id=run_id,
                sample_id=sample_id,
                sample_attempt=sample_attempt,
                kind=kind,
                payload_sha256=payload_sha256,
                status=status,
                now=now,
            )
        )

    def set_task_status(self, task_id: str, status: str, now: datetime | str | None = None) -> None:
        self.tasks.set_task_status(task_id, status, now=now)

    def get_task(self, task_id: str) -> TaskRecord | None:
        return self.tasks.get_task(task_id)

    def list_tasks(self, run_id: str, status: str | None = None) -> tuple[TaskRecord, ...]:
        return self.tasks.list_tasks(run_id, status=status)

    # -- Scheduler ---------------------------------------------------------- #
    def configure_schedule(
        self,
        run_id: str,
        *,
        max_workers: int,
        queue_limit: int,
        **options: Any,
    ) -> RunSchedule:
        priority = int(options.pop("priority", 0))
        max_attempts = int(options.pop("max_attempts", 1))
        now = options.pop("now", None)
        if options:
            raise SchedulerStateConflict(
                f"unexpected configure_schedule options: {sorted(options)}"
            )
        return self.schedules.configure_schedule(
            ScheduleConfig(
                run_id=run_id,
                max_workers=max_workers,
                queue_limit=queue_limit,
                priority=priority,
                max_attempts=max_attempts,
                now=now,
            )
        )

    def get_schedule(self, run_id: str) -> RunSchedule | None:
        return self.schedules.get_schedule(run_id)

    def enqueue_scheduler_jobs(
        self,
        run_id: str,
        sample_ids: tuple[int, ...],
        *,
        payload_sha256: str | Mapping[int, str],
        **options: Any,
    ) -> int:
        tail_sample_ids = frozenset(options.pop("tail_sample_ids", ()))
        kind = str(options.pop("kind", "longmemeval.sample"))
        now = options.pop("now", None)
        if options:
            raise SchedulerStateConflict(f"unexpected enqueue options: {sorted(options)}")
        return self.schedules.enqueue_scheduler_jobs(
            EnqueueJobsRequest(
                run_id=run_id,
                sample_ids=sample_ids,
                payload_sha256=payload_sha256,
                tail_sample_ids=tail_sample_ids,
                kind=kind,
                now=now,
            )
        )

    def get_scheduler_job(self, job_id: str) -> SchedulerJob | None:
        return self.schedules.get_scheduler_job(job_id)

    def list_scheduler_jobs(
        self, run_id: str, status: str | None = None
    ) -> tuple[SchedulerJob, ...]:
        return self.schedules.list_scheduler_jobs(run_id, status=status)

    def recover_expired_scheduler_jobs(self, run_id: str, now: datetime | str | None = None) -> int:
        return self.schedules.recover_expired_scheduler_jobs(run_id, now=now)

    def claim_scheduler_job(
        self,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob | None:
        return self.schedules.claim_scheduler_job(run_id, worker_id, lease_seconds, now=now)

    def renew_scheduler_job(
        self,
        job: SchedulerJob,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob:
        return self.schedules.renew_scheduler_job(job, lease_seconds, now=now)

    def finish_scheduler_job(
        self,
        job: SchedulerJob,
        status: str,
        failure_class: str = "",
        now: datetime | str | None = None,
    ) -> tuple[SchedulerJob, str | None]:
        return self.schedules.finish_scheduler_job(
            job, status, failure_class=failure_class, now=now
        )

    def set_scheduler_state(
        self, run_id: str, state: str, now: datetime | str | None = None
    ) -> RunSchedule:
        return self.schedules.set_scheduler_state(run_id, state, now=now)

    def scheduler_snapshot(self, run_id: str) -> SchedulerSnapshot:
        return self.schedules.scheduler_snapshot(run_id)

    # -- Events, Leases, Stages & Artifacts --------------------------------- #
    def append_event(self, event: Event) -> None:
        self.events.append_event(event)

    def acquire_lease(
        self,
        resource_id: str,
        owner_id: str,
        ttl_seconds: float,
        now: datetime | str | None = None,
    ) -> Lease:
        return self.leases.acquire_lease(resource_id, owner_id, ttl_seconds, now=now)

    def has_active_lease(self, resource_id: str, now: datetime | str | None = None) -> bool:
        return self.leases.has_active_lease(resource_id, now=now)

    def commit_stage(
        self,
        event: Event,
        state: StageState,
        lease: Lease,
        now: datetime | str | None = None,
    ) -> None:
        self.events.commit_stage(event, state, lease, now=now)

    def get_stage_state(self, stage_execution_id: str) -> StageState | None:
        return self.events.get_stage_state(stage_execution_id)

    def list_stage_states(self, run_id: str) -> tuple[StageState, ...]:
        return self.events.list_stage_states(run_id)

    def get_event(self, event_id: str) -> Event | None:
        return self.events.get_event(event_id)

    def list_events(self, run_id: str, event_type: str | None = None) -> tuple[Event, ...]:
        return self.events.list_events(run_id, event_type=event_type)

    def replay_stage_projection(self, run_id: str) -> int:
        return self.events.replay_stage_projection(run_id)

    def get_artifact(self, path: str, sha256: str) -> ArtifactRef | None:
        return self.events.get_artifact(path, sha256)

    # -- Memory Store References -------------------------------------------- #
    def add_memory_store_reference(
        self,
        memory_store_id: str,
        run_id: str,
        purpose: str,
        **options: Any,
    ) -> None:
        self.tasks.add_memory_store_reference(memory_store_id, run_id, purpose, **options)

    def active_memory_store_references(self, memory_store_id: str) -> tuple[tuple[str, str], ...]:
        return self.tasks.active_memory_store_references(memory_store_id)

    def list_active_memory_store_references(self) -> tuple[tuple[str, str, str], ...]:
        return self.tasks.list_active_memory_store_references()


__all__ = [
    "SCHEMA_VERSION",
    "LeaseConflict",
    "LeaseValidationError",
    "ProjectionConflict",
    "RunRecord",
    "RunSchedule",
    "RunStore",
    "RunStoreError",
    "SchedulerJob",
    "SchedulerLeaseConflict",
    "SchedulerQueueFull",
    "SchedulerSnapshot",
    "SchedulerStateConflict",
    "TaskRecord",
]
