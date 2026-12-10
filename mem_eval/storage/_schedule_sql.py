"""Internal SQL transaction helpers for ``ScheduleRepository``."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.storage.event_repo import EventRepository
from mem_eval.storage.schema import (
    SchedulerJob,
    SchedulerLeaseConflict,
    iso_utc,
    now_utc,
)


def scheduler_job_id(
    run_id: str,
    sample_id: int,
    sample_attempt: int,
    kind: str,
) -> str:
    """Deterministic SHA-256 job_id for a scheduler sample attempt."""
    return canonical_sha256(
        {
            "schema_version": 1,
            "run_id": run_id,
            "sample_id": sample_id,
            "sample_attempt": sample_attempt,
            "kind": kind,
        }
    )


def validate_running_lease(
    row: sqlite3.Row | None,
    job: SchedulerJob,
    current: datetime,
) -> None:
    """Fail closed when ``row`` does not hold an active matching lease for ``job``."""
    if row is None or row["status"] != "running":
        raise SchedulerLeaseConflict("scheduler job lease is stale or expired")
    owner_match = (
        row["lease_owner"] == job.lease_owner
        and row["lease_token"] == job.lease_token
        and int(row["lease_epoch"]) == job.lease_epoch
    )
    if (
        not owner_match
        or not row["lease_expires_at"]
        or now_utc(row["lease_expires_at"]) <= current
    ):
        raise SchedulerLeaseConflict("scheduler job lease is stale or expired")


def insert_job_and_task(
    connection: sqlite3.Connection,
    job_params: tuple[str, str, int, int, str, int, str, str],
) -> None:
    """Insert a queued scheduler_job and matching pending task row idempotently."""
    job_id, run_id, sample_id, attempt, kind, priority, payload_hash, ts = job_params
    connection.execute(
        """
        INSERT INTO scheduler_jobs(
          job_id, run_id, sample_id, sample_attempt, kind, status, priority,
          payload_sha256, available_at, lease_owner, lease_token, lease_epoch,
          lease_expires_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, '', '', 0, '', ?, ?)
        ON CONFLICT(job_id) DO NOTHING
        """,
        (job_id, run_id, sample_id, attempt, kind, priority, payload_hash, ts, ts, ts),
    )
    connection.execute(
        """
        INSERT INTO tasks(
          task_id, run_id, sample_id, sample_attempt, kind, status,
          payload_sha256, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
        ON CONFLICT(task_id) DO NOTHING
        """,
        (job_id, run_id, sample_id, attempt, kind, payload_hash, ts, ts),
    )


def recover_expired_in_tx(
    connection: sqlite3.Connection,
    run_id: str,
    current: datetime,
) -> int:
    """Requeue or cancel running scheduler jobs whose leases have expired."""
    timestamp = iso_utc(current)
    rows = connection.execute(
        "SELECT * FROM scheduler_jobs WHERE run_id=? AND status='running'",
        (run_id,),
    ).fetchall()
    schedule = connection.execute(
        "SELECT state FROM run_schedules WHERE run_id=?",
        (run_id,),
    ).fetchone()
    cancelled = schedule is not None and schedule["state"] == "cancelled"
    recovered = 0
    for row in rows:
        if row["lease_expires_at"] and now_utc(row["lease_expires_at"]) > current:
            continue
        job_status = "cancelled" if cancelled else "queued"
        task_status = "cancelled" if cancelled else "pending"
        connection.execute(
            "UPDATE scheduler_jobs SET status=?, lease_owner='', lease_token='', "
            "lease_expires_at='', updated_at=? WHERE job_id=?",
            (job_status, timestamp, row["job_id"]),
        )
        connection.execute(
            "UPDATE tasks SET status=?, updated_at=? WHERE task_id=? AND status='running'",
            (task_status, timestamp, row["job_id"]),
        )
        EventRepository.insert_event(
            connection,
            EventRepository.make_control_event(
                "scheduler.job.recovered",
                run_id,
                timestamp,
                {
                    "job_id": row["job_id"],
                    "expired_owner": row["lease_owner"],
                    "result_status": job_status,
                },
                sample_id=int(row["sample_id"]),
                sample_attempt=int(row["sample_attempt"]),
                worker_id=row["lease_owner"] or None,
            ),
        )
        recovered += 1
    return recovered


__all__ = [
    "insert_job_and_task",
    "recover_expired_in_tx",
    "scheduler_job_id",
    "validate_running_lease",
]
