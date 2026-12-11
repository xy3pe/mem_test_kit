"""Scheduler configuration, bounded job queue, fenced claims, and recovery repository."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mem_eval.storage._schedule_sql import (
    insert_job_and_task,
    recover_expired_in_tx,
    scheduler_job_id,
    validate_running_lease,
)
from mem_eval.storage.event_repo import EventRepository
from mem_eval.storage.schema import (
    RunSchedule,
    RunStoreError,
    SchedulerJob,
    SchedulerQueueFull,
    SchedulerSnapshot,
    SchedulerStateConflict,
    connect_sqlite,
    iso_utc,
    now_utc,
    write_transaction,
)


@dataclass(frozen=True)
class ScheduleConfig:
    run_id: str
    max_workers: int
    queue_limit: int
    priority: int
    max_attempts: int
    now: datetime | str | None = None


@dataclass(frozen=True)
class EnqueueJobsRequest:
    run_id: str
    sample_ids: tuple[int, ...]
    payload_sha256: str | Mapping[int, str]
    tail_sample_ids: frozenset[int] = frozenset()
    kind: str = "longmemeval.sample"
    now: datetime | str | None = None


def _schedule_from_row(row: sqlite3.Row) -> RunSchedule:
    return RunSchedule(**dict(row))


def _job_from_row(row: sqlite3.Row) -> SchedulerJob:
    return SchedulerJob(**dict(row))


class ScheduleRepository:
    """Repository for ``run_schedules`` and ``scheduler_jobs`` tables."""

    def __init__(self, database_path: Path, *, read_only: bool = False) -> None:
        self.database_path = database_path
        self._read_only = read_only

    @staticmethod
    def scheduler_job_id(
        run_id: str,
        sample_id: int,
        sample_attempt: int,
        kind: str,
    ) -> str:
        return scheduler_job_id(run_id, sample_id, sample_attempt, kind)

    def configure_schedule(self, spec: ScheduleConfig) -> RunSchedule:
        if spec.max_workers <= 0 or spec.queue_limit <= 0 or spec.max_attempts <= 0:
            raise SchedulerStateConflict(
                "max_workers, queue_limit, and max_attempts must be positive"
            )
        timestamp = iso_utc(now_utc(spec.now))
        with write_transaction(self.database_path) as connection:
            run = connection.execute(
                "SELECT status FROM runs WHERE run_id = ?", (spec.run_id,)
            ).fetchone()
            if run is None:
                raise SchedulerStateConflict(f"unknown run: {spec.run_id}")
            connection.execute(
                """
                INSERT INTO run_schedules(
                  run_id, state, max_workers, queue_limit, priority,
                  max_attempts, created_at, updated_at
                ) VALUES (?, 'running', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                  max_workers=excluded.max_workers,
                  queue_limit=excluded.queue_limit,
                  priority=excluded.priority,
                  max_attempts=excluded.max_attempts,
                  updated_at=excluded.updated_at
                """,
                (
                    spec.run_id,
                    spec.max_workers,
                    spec.queue_limit,
                    spec.priority,
                    spec.max_attempts,
                    timestamp,
                    timestamp,
                ),
            )
            EventRepository.insert_event(
                connection,
                EventRepository.make_control_event(
                    "scheduler.configured",
                    spec.run_id,
                    timestamp,
                    {
                        "max_workers": spec.max_workers,
                        "queue_limit": spec.queue_limit,
                        "priority": spec.priority,
                        "max_attempts": spec.max_attempts,
                    },
                ),
            )
        schedule = self.get_schedule(spec.run_id)
        if schedule is None:
            raise RunStoreError(f"failed to read configured schedule: {spec.run_id}")
        return schedule

    def get_schedule(self, run_id: str) -> RunSchedule | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id = ?", (run_id,)
            ).fetchone()
        return None if row is None else _schedule_from_row(row)

    @staticmethod
    def _resolve_payloads(
        normalized: tuple[int, ...],
        payload_sha256: str | Mapping[int, str],
    ) -> dict[int, str]:
        if isinstance(payload_sha256, str):
            payloads = {sample_id: payload_sha256 for sample_id in normalized}
        else:
            payloads = dict(payload_sha256)
            missing = [sample_id for sample_id in normalized if sample_id not in payloads]
            if missing:
                raise SchedulerStateConflict(f"missing payload hashes for samples: {missing}")
        if any(not payloads[sample_id] for sample_id in normalized):
            raise SchedulerStateConflict("payload hashes must be non-empty")
        return payloads

    def enqueue_scheduler_jobs(self, req: EnqueueJobsRequest) -> int:
        normalized = tuple(dict.fromkeys(req.sample_ids))
        if not normalized or any(sample < 0 for sample in normalized):
            raise SchedulerStateConflict("sample ids must be non-negative and non-empty")
        payloads = self._resolve_payloads(normalized, req.payload_sha256)
        timestamp = iso_utc(now_utc(req.now))
        with write_transaction(self.database_path) as connection:
            schedule_row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id = ?", (req.run_id,)
            ).fetchone()
            if schedule_row is None:
                raise SchedulerStateConflict(f"run is not configured: {req.run_id}")
            schedule = _schedule_from_row(schedule_row)
            if schedule.state == "cancelled":
                raise SchedulerStateConflict("cancelled run cannot accept jobs")
            pending: list[tuple[str, int, int]] = []
            for sample_id in normalized:
                job_id = scheduler_job_id(req.run_id, sample_id, 1, req.kind)
                existing = connection.execute(
                    "SELECT payload_sha256 FROM scheduler_jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                if existing is not None:
                    if existing["payload_sha256"] != payloads[sample_id]:
                        raise SchedulerStateConflict(f"job payload differs: {job_id}")
                    continue
                prio = (
                    schedule.priority - 1 if sample_id in req.tail_sample_ids else schedule.priority
                )
                pending.append((job_id, sample_id, prio))
            active = int(
                connection.execute(
                    "SELECT COUNT(*) FROM scheduler_jobs "
                    "WHERE run_id=? AND status IN ('queued','running')",
                    (req.run_id,),
                ).fetchone()[0]
            )
            if active + len(pending) > schedule.queue_limit:
                raise SchedulerQueueFull(
                    f"queue limit exceeded: active={active} incoming={len(pending)} "
                    f"limit={schedule.queue_limit}"
                )
            for job_id, sample_id, priority in pending:
                insert_job_and_task(
                    connection,
                    (
                        job_id,
                        req.run_id,
                        sample_id,
                        1,
                        req.kind,
                        priority,
                        payloads[sample_id],
                        timestamp,
                    ),
                )
            if pending:
                EventRepository.insert_event(
                    connection,
                    EventRepository.make_control_event(
                        "scheduler.jobs.enqueued",
                        req.run_id,
                        timestamp,
                        {"created": len(pending), "sample_ids": [item[1] for item in pending]},
                    ),
                )
            return len(pending)

    def get_scheduler_job(self, job_id: str) -> SchedulerJob | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return None if row is None else _job_from_row(row)

    def list_scheduler_jobs(
        self, run_id: str, status: str | None = None
    ) -> tuple[SchedulerJob, ...]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            if status is None:
                rows = connection.execute(
                    "SELECT * FROM scheduler_jobs WHERE run_id = ? "
                    "ORDER BY created_at, sample_id, job_id",
                    (run_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM scheduler_jobs WHERE run_id = ? AND status = ? "
                    "ORDER BY created_at, sample_id, job_id",
                    (run_id, status),
                ).fetchall()
        return tuple(_job_from_row(row) for row in rows)

    def recover_expired_scheduler_jobs(self, run_id: str, now: datetime | str | None = None) -> int:
        current = now_utc(now)
        with write_transaction(self.database_path) as connection:
            return recover_expired_in_tx(connection, run_id, current)

    def claim_scheduler_job(
        self,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob | None:
        if not worker_id or lease_seconds <= 0:
            raise SchedulerStateConflict("worker_id and positive lease are required")
        current = now_utc(now)
        timestamp = iso_utc(current)
        expires = iso_utc(datetime.fromtimestamp(current.timestamp() + lease_seconds, UTC))
        with write_transaction(self.database_path) as connection:
            recover_expired_in_tx(connection, run_id, current)
            schedule_row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id=?", (run_id,)
            ).fetchone()
            if schedule_row is None:
                raise SchedulerStateConflict(f"run is not configured: {run_id}")
            schedule = _schedule_from_row(schedule_row)
            if schedule.state != "running":
                return None
            running = int(
                connection.execute(
                    "SELECT COUNT(*) FROM scheduler_jobs WHERE run_id=? AND status='running'",
                    (run_id,),
                ).fetchone()[0]
            )
            if running >= schedule.max_workers:
                return None
            row = connection.execute(
                "SELECT * FROM scheduler_jobs WHERE run_id=? AND status='queued' "
                "AND available_at<=? ORDER BY priority DESC, created_at, sample_id, job_id LIMIT 1",
                (run_id, timestamp),
            ).fetchone()
            if row is None:
                return None
            epoch = int(row["lease_epoch"]) + 1
            token = secrets.token_urlsafe(24)
            connection.execute(
                "UPDATE scheduler_jobs SET status='running', lease_owner=?, lease_token=?, "
                "lease_epoch=?, lease_expires_at=?, updated_at=? "
                "WHERE job_id=? AND status='queued'",
                (worker_id, token, epoch, expires, timestamp, row["job_id"]),
            )
            connection.execute(
                "UPDATE tasks SET status='running', updated_at=? WHERE task_id=?",
                (timestamp, row["job_id"]),
            )
            EventRepository.insert_event(
                connection,
                EventRepository.make_control_event(
                    "scheduler.job.claimed",
                    run_id,
                    timestamp,
                    {"job_id": row["job_id"], "lease_epoch": epoch, "lease_expires_at": expires},
                    sample_id=int(row["sample_id"]),
                    sample_attempt=int(row["sample_attempt"]),
                    worker_id=worker_id,
                ),
            )
            claimed_row = connection.execute(
                "SELECT * FROM scheduler_jobs WHERE job_id=?", (row["job_id"],)
            ).fetchone()
            return _job_from_row(claimed_row)

    def renew_scheduler_job(
        self,
        job: SchedulerJob,
        lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob:
        if lease_seconds <= 0:
            raise SchedulerStateConflict("lease_seconds must be positive")
        current = now_utc(now)
        expires = iso_utc(datetime.fromtimestamp(current.timestamp() + lease_seconds, UTC))
        with write_transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_jobs WHERE job_id=?", (job.job_id,)
            ).fetchone()
            validate_running_lease(row, job, current)
            connection.execute(
                "UPDATE scheduler_jobs SET lease_expires_at=?, updated_at=? WHERE job_id=?",
                (expires, iso_utc(current), job.job_id),
            )
        renewed = self.get_scheduler_job(job.job_id)
        if renewed is None:
            raise RunStoreError(f"failed to read renewed job: {job.job_id}")
        return renewed

    def finish_scheduler_job(
        self,
        job: SchedulerJob,
        status: str,
        failure_class: str = "",
        now: datetime | str | None = None,
    ) -> tuple[SchedulerJob, str | None]:
        if status not in {"succeeded", "failed", "blocked", "cancelled"}:
            raise SchedulerStateConflict(f"invalid terminal job status: {status}")
        current = now_utc(now)
        timestamp = iso_utc(current)
        retry_job_id: str | None = None
        with write_transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_jobs WHERE job_id=?", (job.job_id,)
            ).fetchone()
            validate_running_lease(row, job, current)
            connection.execute(
                "UPDATE scheduler_jobs SET status=?, lease_owner='', lease_token='', "
                "lease_expires_at='', updated_at=? WHERE job_id=?",
                (status, timestamp, job.job_id),
            )
            connection.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE task_id=?",
                (status, timestamp, job.job_id),
            )
            schedule_row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id=?", (job.run_id,)
            ).fetchone()
            if schedule_row is None:
                raise SchedulerStateConflict(f"run is not configured: {job.run_id}")
            schedule = _schedule_from_row(schedule_row)
            if (
                status == "failed"
                and schedule.state != "cancelled"
                and int(row["sample_attempt"]) < schedule.max_attempts
            ):
                next_attempt = int(row["sample_attempt"]) + 1
                retry_job_id = scheduler_job_id(
                    job.run_id, int(row["sample_id"]), next_attempt, row["kind"]
                )
                insert_job_and_task(
                    connection,
                    (
                        retry_job_id,
                        job.run_id,
                        int(row["sample_id"]),
                        next_attempt,
                        row["kind"],
                        int(row["priority"]),
                        row["payload_sha256"],
                        timestamp,
                    ),
                )
            EventRepository.insert_event(
                connection,
                EventRepository.make_control_event(
                    "scheduler.job.finished",
                    job.run_id,
                    timestamp,
                    {
                        "job_id": job.job_id,
                        "status": status,
                        "failure_class": failure_class,
                        "retry_job_id": retry_job_id,
                    },
                    sample_id=int(row["sample_id"]),
                    sample_attempt=int(row["sample_attempt"]),
                    worker_id=job.lease_owner,
                ),
            )
            if schedule.state == "cancelled":
                running = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM scheduler_jobs WHERE run_id=? AND status='running'",
                        (job.run_id,),
                    ).fetchone()[0]
                )
                if running == 0:
                    connection.execute(
                        "UPDATE runs SET status='cancelled', updated_at=? WHERE run_id=?",
                        (timestamp, job.run_id),
                    )
            finished = _job_from_row(
                connection.execute(
                    "SELECT * FROM scheduler_jobs WHERE job_id=?", (job.job_id,)
                ).fetchone()
            )
        return finished, retry_job_id

    def set_scheduler_state(
        self, run_id: str, state: str, now: datetime | str | None = None
    ) -> RunSchedule:
        if state not in {"running", "paused", "draining", "cancelled"}:
            raise SchedulerStateConflict(f"invalid schedule state: {state}")
        timestamp = iso_utc(now_utc(now))
        with write_transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                raise SchedulerStateConflict(f"run is not configured: {run_id}")
            previous = row["state"]
            if state == "running" and previous not in {"paused", "draining"}:
                raise SchedulerStateConflict(f"cannot resume scheduler from {previous}")
            connection.execute(
                "UPDATE run_schedules SET state=?, updated_at=? WHERE run_id=?",
                (state, timestamp, run_id),
            )
            if state == "cancelled":
                connection.execute(
                    "UPDATE scheduler_jobs SET status='cancelled', updated_at=? "
                    "WHERE run_id=? AND status='queued'",
                    (timestamp, run_id),
                )
                connection.execute(
                    "UPDATE tasks SET status='cancelled', updated_at=? "
                    "WHERE run_id=? AND status='pending'",
                    (timestamp, run_id),
                )
                running = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM scheduler_jobs WHERE run_id=? AND status='running'",
                        (run_id,),
                    ).fetchone()[0]
                )
                run_status = "draining" if running else "cancelled"
            else:
                run_status = state
            connection.execute(
                "UPDATE runs SET status=?, updated_at=? WHERE run_id=?",
                (run_status, timestamp, run_id),
            )
            EventRepository.insert_event(
                connection,
                EventRepository.make_control_event(
                    "scheduler.state.changed",
                    run_id,
                    timestamp,
                    {"previous": previous, "state": state, "run_status": run_status},
                ),
            )
        schedule = self.get_schedule(run_id)
        if schedule is None:
            raise RunStoreError(f"failed to read updated schedule: {run_id}")
        return schedule

    def scheduler_snapshot(self, run_id: str) -> SchedulerSnapshot:
        schedule = self.get_schedule(run_id)
        if schedule is None:
            raise SchedulerStateConflict(f"run is not configured: {run_id}")
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS count FROM scheduler_jobs "
                "WHERE run_id=? GROUP BY status",
                (run_id,),
            ).fetchall()
        counts = {row["status"]: int(row["count"]) for row in rows}
        return SchedulerSnapshot(
            schedule=schedule,
            queued=counts.get("queued", 0),
            running=counts.get("running", 0),
            succeeded=counts.get("succeeded", 0),
            failed=counts.get("failed", 0),
            blocked=counts.get("blocked", 0),
            cancelled=counts.get("cancelled", 0),
        )


__all__ = ["EnqueueJobsRequest", "ScheduleConfig", "ScheduleRepository"]
