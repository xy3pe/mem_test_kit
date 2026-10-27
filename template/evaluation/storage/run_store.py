"""Transactional SQLite state projection, events, and fenced lease primitives."""

from __future__ import annotations

import json
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Optional

from ..contracts.events import Event, EventActor, EventContext, serialize_event
from ..contracts.specs import (
    ArtifactRef,
    ContractError,
    Lease,
    StageResult,
    StageState,
    StageStatus,
    canonical_json_bytes,
    canonical_sha256,
)


class RunStoreError(RuntimeError):
    """Base error for RunStore persistence failures."""


class LeaseConflict(RunStoreError):
    """A lease is active or SQLite could not acquire the write transaction."""


class LeaseValidationError(RunStoreError):
    """A stage commit presented a stale or invalid lease."""


class ProjectionConflict(RunStoreError):
    """An append-only event conflicts with the state projection."""


class SchedulerQueueFull(RunStoreError):
    """The bounded scheduler queue cannot accept another job."""


class SchedulerLeaseConflict(RunStoreError):
    """A scheduler job lease is stale, expired, or owned by another worker."""


class SchedulerStateConflict(RunStoreError):
    """A scheduler operation is invalid for the current run state."""


_SQLITE_TIMEOUT_SECONDS = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30_000


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    status: str
    method_fingerprint: str
    deployment_id: str
    attempt_id: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    run_id: str
    sample_id: int
    sample_attempt: int
    kind: str
    status: str
    payload_sha256: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class RunSchedule:
    run_id: str
    state: str
    max_workers: int
    queue_limit: int
    priority: int
    max_attempts: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SchedulerJob:
    job_id: str
    run_id: str
    sample_id: int
    sample_attempt: int
    kind: str
    status: str
    priority: int
    payload_sha256: str
    available_at: str
    lease_owner: str
    lease_token: str
    lease_epoch: int
    lease_expires_at: str
    created_at: str
    updated_at: str

    @property
    def terminal(self) -> bool:
        return self.status in {
            "succeeded", "failed", "blocked", "cancelled"
        }


@dataclass(frozen=True)
class SchedulerSnapshot:
    schedule: RunSchedule
    queued: int
    running: int
    succeeded: int
    failed: int
    blocked: int
    cancelled: int

    @property
    def terminal(self) -> bool:
        if self.schedule.state == "cancelled":
            return self.running == 0
        return (
            self.schedule.state == "draining"
            and self.queued == 0
            and self.running == 0
        )

    @property
    def state(self) -> str:
        return self.schedule.state

    @property
    def max_workers(self) -> int:
        return self.schedule.max_workers


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    method_fingerprint TEXT NOT NULL,
    deployment_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    sample_id INTEGER NOT NULL,
    sample_attempt INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, sample_id, sample_attempt, kind)
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    body BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    PRIMARY KEY (path, sha256)
);
CREATE TABLE IF NOT EXISTS stage_states (
    stage_execution_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    sample_id INTEGER,
    sample_attempt INTEGER NOT NULL,
    stage_name TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    result_json BLOB
);
CREATE TABLE IF NOT EXISTS leases (
    resource_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    token TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_store_references (
    memory_store_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    active INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(memory_store_id, run_id, purpose)
);
CREATE TABLE IF NOT EXISTS run_schedules (
    run_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    max_workers INTEGER NOT NULL,
    queue_limit INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scheduler_jobs (
    job_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    sample_id INTEGER NOT NULL,
    sample_attempt INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL,
    payload_sha256 TEXT NOT NULL,
    available_at TEXT NOT NULL,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_token TEXT NOT NULL DEFAULT '',
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    lease_expires_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, sample_id, sample_attempt, kind)
);
CREATE INDEX IF NOT EXISTS events_by_run ON events(run_id, occurred_at);
CREATE INDEX IF NOT EXISTS stage_states_by_run ON stage_states(run_id, stage_name);
CREATE INDEX IF NOT EXISTS store_references_by_store
  ON memory_store_references(memory_store_id, active);
CREATE INDEX IF NOT EXISTS scheduler_jobs_by_run_status
  ON scheduler_jobs(run_id, status, priority DESC, created_at, job_id);
"""

_RUN_STATUSES = frozenset(
    {"pending", "running", "draining", "completed", "failed", "paused", "cancelled"}
)
_TASK_STATUSES = frozenset(
    {
        "pending",
        "running",
        "pending_verification",
        "succeeded",
        "failed",
        "blocked",
        "infra_deferred",
        "cancelled",
    }
)


def _now_utc(value: datetime | str | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(instant: datetime) -> str:
    return instant.isoformat(timespec="microseconds")


def _deserialize_stage_result(raw: Optional[bytes]) -> Optional[StageResult]:
    if raw is None:
        return None
    payload = json.loads(bytes(raw).decode("utf-8"))
    return StageResult(
        status=StageStatus(payload["status"]),
        artifacts=tuple(
            ArtifactRef(
                path=item["path"],
                sha256=item["sha256"],
                size=item["size"],
                media_type=item["media_type"],
            )
            for item in payload.get("artifacts", [])
        ),
        metrics=payload.get("metrics", {}),
        diagnostics=payload.get("diagnostics", {}),
    )


def _deserialize_stage_state(payload: Mapping[str, object]) -> StageState:
    try:
        result_payload = payload.get("result")
        result = None
        if isinstance(result_payload, Mapping):
            result = StageResult(
                status=StageStatus(str(result_payload["status"])),
                artifacts=tuple(
                    ArtifactRef(
                        path=str(item["path"]),
                        sha256=str(item["sha256"]),
                        size=int(item["size"]),
                        media_type=str(item["media_type"]),
                    )
                    for item in result_payload.get("artifacts", [])
                ),
                metrics=dict(result_payload.get("metrics", {})),
                diagnostics=dict(result_payload.get("diagnostics", {})),
            )
        return StageState(
            stage_execution_id=str(payload["stage_execution_id"]),
            run_id=str(payload["run_id"]),
            sample_id=None if payload.get("sample_id") is None else int(payload["sample_id"]),
            sample_attempt=int(payload["sample_attempt"]),
            stage_name=str(payload["stage_name"]),
            input_sha256=str(payload["input_sha256"]),
            status=StageStatus(str(payload["status"])),
            updated_at=str(payload["updated_at"]),
            result=result,
        )
    except (KeyError, TypeError, ValueError, ContractError) as exc:
        raise ProjectionConflict(f"invalid stage_state event payload: {exc}") from exc


class RunStore:
    """SQLite RunStore with append-only events and fenced Stage leases."""

    def __init__(self, database_path: str | Path, *, read_only: bool = False) -> None:
        self.database_path = Path(database_path).resolve()
        self._read_only = read_only
        if read_only:
            if not self.database_path.is_file():
                raise RunStoreError(
                    f"read-only RunStore does not exist: {self.database_path}"
                )
            return
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)
            connection.commit()
        finally:
            connection.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._read_only:
            connection = sqlite3.connect(
                f"{self.database_path.as_uri()}?mode=ro",
                uri=True,
                timeout=_SQLITE_TIMEOUT_SECONDS,
            )
        else:
            connection = sqlite3.connect(
                str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
            )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            if self._read_only:
                connection.execute("PRAGMA query_only=ON")
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _map_busy(error: sqlite3.OperationalError) -> None:
        message = str(error).lower()
        if "locked" in message or "busy" in message:
            raise LeaseConflict(f"SQLite write transaction unavailable: {error}") from error
        raise error

    def register_run(
        self,
        run_id: str,
        method_fingerprint: str,
        deployment_id: str,
        attempt_id: str,
        status: str = "running",
        now: datetime | str | None = None,
    ) -> RunRecord:
        if not all((run_id, method_fingerprint, deployment_id, attempt_id)):
            raise RunStoreError("run registration fields are required")
        if status not in _RUN_STATUSES:
            raise RunStoreError(f"invalid run status: {status}")
        timestamp = _iso(_now_utc(now))
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO runs(
                      run_id, status, method_fingerprint, deployment_id,
                      attempt_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, status, method_fingerprint, deployment_id, attempt_id, timestamp, timestamp),
                )
            else:
                if (
                    existing["method_fingerprint"] != method_fingerprint
                    or existing["deployment_id"] != deployment_id
                    or existing["attempt_id"] != attempt_id
                ):
                    raise ProjectionConflict("run identity differs from existing record")
                connection.execute(
                    "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (status, timestamp, run_id),
                )
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        run = self.get_run(run_id)
        assert run is not None
        return run

    def set_run_status(
        self,
        run_id: str,
        status: str,
        now: datetime | str | None = None,
    ) -> None:
        if status not in _RUN_STATUSES:
            raise RunStoreError(f"invalid run status: {status}")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (status, _iso(_now_utc(now)), run_id),
            )
            if cursor.rowcount != 1:
                raise RunStoreError(f"unknown run: {run_id}")
            connection.commit()

    def get_run(self, run_id: str) -> Optional[RunRecord]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return None if row is None else RunRecord(**dict(row))

    def list_runs(self, status: str | None = None) -> tuple[RunRecord, ...]:
        with self._connect() as connection:
            if status is None:
                rows = connection.execute(
                    "SELECT * FROM runs ORDER BY created_at, run_id"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM runs WHERE status = ? ORDER BY created_at, run_id",
                    (status,),
                ).fetchall()
        return tuple(RunRecord(**dict(row)) for row in rows)

    def register_task(
        self,
        task_id: str,
        run_id: str,
        sample_id: int,
        sample_attempt: int,
        kind: str,
        payload_sha256: str,
        status: str = "pending",
        now: datetime | str | None = None,
    ) -> TaskRecord:
        if status not in _TASK_STATUSES:
            raise RunStoreError(f"invalid task status: {status}")
        timestamp = _iso(_now_utc(now))
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO tasks(
                  task_id, run_id, sample_id, sample_attempt, kind, status,
                  payload_sha256, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                  status=excluded.status,
                  payload_sha256=excluded.payload_sha256,
                  updated_at=excluded.updated_at
                """,
                (
                    task_id, run_id, sample_id, sample_attempt, kind, status,
                    payload_sha256, timestamp, timestamp,
                ),
            )
            connection.commit()
        task = self.get_task(task_id)
        assert task is not None
        return task

    def set_task_status(
        self,
        task_id: str,
        status: str,
        now: datetime | str | None = None,
    ) -> None:
        if status not in _TASK_STATUSES:
            raise RunStoreError(f"invalid task status: {status}")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                (status, _iso(_now_utc(now)), task_id),
            )
            if cursor.rowcount != 1:
                raise RunStoreError(f"unknown task: {task_id}")
            connection.commit()

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return None if row is None else TaskRecord(**dict(row))

    def list_tasks(
        self, run_id: str, status: str | None = None
    ) -> tuple[TaskRecord, ...]:
        with self._connect() as connection:
            if status is None:
                rows = connection.execute(
                    "SELECT * FROM tasks WHERE run_id = ? "
                    "ORDER BY sample_id, sample_attempt, task_id",
                    (run_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM tasks WHERE run_id = ? AND status = ? "
                    "ORDER BY sample_id, sample_attempt, task_id",
                    (run_id, status),
                ).fetchall()
        return tuple(TaskRecord(**dict(row)) for row in rows)

    @staticmethod
    def scheduler_job_id(
        run_id: str,
        sample_id: int,
        sample_attempt: int,
        kind: str,
    ) -> str:
        return canonical_sha256(
            {
                "schema_version": 1,
                "run_id": run_id,
                "sample_id": sample_id,
                "sample_attempt": sample_attempt,
                "kind": kind,
            }
        )

    @staticmethod
    def _schedule_from_row(row: sqlite3.Row) -> RunSchedule:
        return RunSchedule(**dict(row))

    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> SchedulerJob:
        return SchedulerJob(**dict(row))

    @staticmethod
    def _scheduler_event(
        event_type: str,
        run_id: str,
        occurred_at: str,
        payload: Mapping[str, object],
        *,
        sample_id: int | None = None,
        sample_attempt: int | None = None,
        worker_id: str | None = None,
    ) -> Event:
        return Event(
            schema_version=1,
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            actor=EventActor.CONTROL,
            occurred_at=occurred_at,
            context=EventContext(
                run_id=run_id,
                sample_id=sample_id,
                sample_attempt=sample_attempt,
                worker_id=worker_id,
            ),
            payload=payload,
        )

    @staticmethod
    def _insert_event(connection: sqlite3.Connection, event: Event) -> None:
        connection.execute(
            """
            INSERT INTO events(event_id, run_id, actor, event_type, occurred_at, body)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.context.run_id,
                event.actor.value,
                event.event_type,
                event.occurred_at,
                serialize_event(event),
            ),
        )

    def configure_schedule(
        self,
        run_id: str,
        *,
        max_workers: int,
        queue_limit: int,
        priority: int,
        max_attempts: int,
        now: datetime | str | None = None,
    ) -> RunSchedule:
        if max_workers <= 0 or queue_limit <= 0 or max_attempts <= 0:
            raise SchedulerStateConflict(
                "max_workers, queue_limit, and max_attempts must be positive"
            )
        timestamp = _iso(_now_utc(now))
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT status FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if run is None:
                raise SchedulerStateConflict(f"unknown run: {run_id}")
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
                    run_id, max_workers, queue_limit, priority,
                    max_attempts, timestamp, timestamp,
                ),
            )
            event = self._scheduler_event(
                "scheduler.configured",
                run_id,
                timestamp,
                {
                    "max_workers": max_workers,
                    "queue_limit": queue_limit,
                    "priority": priority,
                    "max_attempts": max_attempts,
                },
            )
            self._insert_event(connection, event)
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        schedule = self.get_schedule(run_id)
        assert schedule is not None
        return schedule

    def get_schedule(self, run_id: str) -> RunSchedule | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id = ?", (run_id,)
            ).fetchone()
        return None if row is None else self._schedule_from_row(row)


    def enqueue_scheduler_jobs(
        self,
        run_id: str,
        sample_ids: tuple[int, ...],
        *,
        payload_sha256: str | Mapping[int, str],
        tail_sample_ids: frozenset[int] = frozenset(),
        kind: str = "longmemeval.sample",
        now: datetime | str | None = None,
    ) -> int:
        normalized = tuple(dict.fromkeys(sample_ids))
        if not normalized or any(sample < 0 for sample in normalized):
            raise SchedulerStateConflict("sample ids must be non-negative and non-empty")
        if isinstance(payload_sha256, str):
            payloads = {sample_id: payload_sha256 for sample_id in normalized}
        else:
            payloads = dict(payload_sha256)
            missing = [sample_id for sample_id in normalized if sample_id not in payloads]
            if missing:
                raise SchedulerStateConflict(
                    f"missing payload hashes for samples: {missing}"
                )
        if any(not payloads[sample_id] for sample_id in normalized):
            raise SchedulerStateConflict("payload hashes must be non-empty")
        timestamp = _iso(_now_utc(now))
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        created = 0
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            schedule_row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id = ?", (run_id,)
            ).fetchone()
            if schedule_row is None:
                raise SchedulerStateConflict(f"run is not configured: {run_id}")
            schedule = self._schedule_from_row(schedule_row)
            if schedule.state == "cancelled":
                raise SchedulerStateConflict("cancelled run cannot accept jobs")
            pending: list[tuple[str, int, int]] = []
            for sample_id in normalized:
                job_id = self.scheduler_job_id(run_id, sample_id, 1, kind)
                existing = connection.execute(
                    "SELECT * FROM scheduler_jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                if existing is not None:
                    if existing["payload_sha256"] != payloads[sample_id]:
                        raise SchedulerStateConflict(f"job payload differs: {job_id}")
                    continue
                priority = schedule.priority - 1 if sample_id in tail_sample_ids else schedule.priority
                pending.append((job_id, sample_id, priority))
            active = connection.execute(
                "SELECT COUNT(*) FROM scheduler_jobs WHERE run_id=? AND status IN ('queued','running')",
                (run_id,),
            ).fetchone()[0]
            if active + len(pending) > schedule.queue_limit:
                raise SchedulerQueueFull(
                    f"queue limit exceeded: active={active} incoming={len(pending)} limit={schedule.queue_limit}"
                )
            for job_id, sample_id, priority in pending:
                payload_sha256 = payloads[sample_id]
                connection.execute(
                    """
                    INSERT INTO scheduler_jobs(
                      job_id, run_id, sample_id, sample_attempt, kind, status,
                      priority, payload_sha256, available_at, lease_owner,
                      lease_token, lease_epoch, lease_expires_at,
                      created_at, updated_at
                    ) VALUES (?, ?, ?, 1, ?, 'queued', ?, ?, ?, '', '', 0, '', ?, ?)
                    """,
                    (job_id, run_id, sample_id, kind, priority, payload_sha256,
                     timestamp, timestamp, timestamp),
                )
                connection.execute(
                    """
                    INSERT INTO tasks(
                      task_id, run_id, sample_id, sample_attempt, kind, status,
                      payload_sha256, created_at, updated_at
                    ) VALUES (?, ?, ?, 1, ?, 'pending', ?, ?, ?)
                    ON CONFLICT(task_id) DO NOTHING
                    """,
                    (job_id, run_id, sample_id, kind, payload_sha256, timestamp, timestamp),
                )
                created += 1
            if created:
                self._insert_event(connection, self._scheduler_event(
                    "scheduler.jobs.enqueued", run_id, timestamp,
                    {"created": created, "sample_ids": [item[1] for item in pending]},
                ))
            connection.commit()
            return created
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_scheduler_job(self, job_id: str) -> SchedulerJob | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return None if row is None else self._job_from_row(row)

    def list_scheduler_jobs(
        self, run_id: str, status: str | None = None
    ) -> tuple[SchedulerJob, ...]:
        with self._connect() as connection:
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
        return tuple(self._job_from_row(row) for row in rows)

    def _recover_expired_scheduler_jobs(
        self, connection: sqlite3.Connection, run_id: str, current: datetime
    ) -> int:
        timestamp = _iso(current)
        rows = connection.execute(
            "SELECT * FROM scheduler_jobs WHERE run_id=? AND status='running'",
            (run_id,),
        ).fetchall()
        schedule = connection.execute(
            "SELECT state FROM run_schedules WHERE run_id=?", (run_id,)
        ).fetchone()
        cancelled = schedule is not None and schedule["state"] == "cancelled"
        recovered = 0
        for row in rows:
            if row["lease_expires_at"] and _now_utc(row["lease_expires_at"]) > current:
                continue
            job_status = "cancelled" if cancelled else "queued"
            task_status = "cancelled" if cancelled else "pending"
            connection.execute(
                "UPDATE scheduler_jobs SET status=?, lease_owner='', lease_token='', "
                "lease_expires_at='', updated_at=? WHERE job_id=?",
                (job_status, timestamp, row["job_id"]),
            )
            connection.execute(
                "UPDATE tasks SET status=?, updated_at=? "
                "WHERE task_id=? AND status='running'",
                (task_status, timestamp, row["job_id"]),
            )
            self._insert_event(connection, self._scheduler_event(
                "scheduler.job.recovered", run_id, timestamp,
                {
                    "job_id": row["job_id"],
                    "expired_owner": row["lease_owner"],
                    "result_status": job_status,
                },
                sample_id=int(row["sample_id"]),
                sample_attempt=int(row["sample_attempt"]),
                worker_id=row["lease_owner"] or None,
            ))
            recovered += 1
        return recovered

    def recover_expired_scheduler_jobs(
        self, run_id: str, now: datetime | str | None = None
    ) -> int:
        current = _now_utc(now)
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            recovered = self._recover_expired_scheduler_jobs(connection, run_id, current)
            connection.commit()
            return recovered
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_scheduler_job(
        self, run_id: str, worker_id: str, lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob | None:
        if not worker_id or lease_seconds <= 0:
            raise SchedulerStateConflict("worker_id and positive lease are required")
        current = _now_utc(now)
        timestamp = _iso(current)
        expires = _iso(datetime.fromtimestamp(current.timestamp() + lease_seconds, timezone.utc))
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            self._recover_expired_scheduler_jobs(connection, run_id, current)
            schedule_row = connection.execute(
                "SELECT * FROM run_schedules WHERE run_id=?", (run_id,)
            ).fetchone()
            if schedule_row is None:
                raise SchedulerStateConflict(f"run is not configured: {run_id}")
            schedule = self._schedule_from_row(schedule_row)
            if schedule.state != "running":
                connection.commit()
                return None
            running = connection.execute(
                "SELECT COUNT(*) FROM scheduler_jobs WHERE run_id=? AND status='running'",
                (run_id,),
            ).fetchone()[0]
            if running >= schedule.max_workers:
                connection.commit()
                return None
            row = connection.execute(
                """
                SELECT * FROM scheduler_jobs
                WHERE run_id=? AND status='queued' AND available_at<=?
                ORDER BY priority DESC, created_at, sample_id, job_id LIMIT 1
                """,
                (run_id, timestamp),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            epoch = int(row["lease_epoch"]) + 1
            token = secrets.token_urlsafe(24)
            connection.execute(
                """UPDATE scheduler_jobs SET status='running', lease_owner=?, lease_token=?,
                lease_epoch=?, lease_expires_at=?, updated_at=? WHERE job_id=? AND status='queued'""",
                (worker_id, token, epoch, expires, timestamp, row["job_id"]),
            )
            connection.execute(
                "UPDATE tasks SET status='running', updated_at=? WHERE task_id=?", (timestamp, row["job_id"])
            )
            self._insert_event(connection, self._scheduler_event(
                "scheduler.job.claimed", run_id, timestamp,
                {"job_id": row["job_id"], "lease_epoch": epoch, "lease_expires_at": expires},
                sample_id=int(row["sample_id"]), sample_attempt=int(row["sample_attempt"]), worker_id=worker_id,
            ))
            claimed = self._job_from_row(connection.execute(
                "SELECT * FROM scheduler_jobs WHERE job_id=?", (row["job_id"],)
            ).fetchone())
            connection.commit()
            return claimed
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def renew_scheduler_job(
        self, job: SchedulerJob, lease_seconds: float,
        now: datetime | str | None = None,
    ) -> SchedulerJob:
        if lease_seconds <= 0:
            raise SchedulerStateConflict("lease_seconds must be positive")
        current = _now_utc(now)
        expires = _iso(datetime.fromtimestamp(current.timestamp() + lease_seconds, timezone.utc))
        connection = sqlite3.connect(str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM scheduler_jobs WHERE job_id=?", (job.job_id,)).fetchone()
            if (
                row is None or row["status"] != "running"
                or row["lease_owner"] != job.lease_owner
                or row["lease_token"] != job.lease_token
                or int(row["lease_epoch"]) != job.lease_epoch
                or not row["lease_expires_at"]
                or _now_utc(row["lease_expires_at"]) <= current
            ):
                raise SchedulerLeaseConflict("scheduler job lease is stale or expired")
            connection.execute(
                "UPDATE scheduler_jobs SET lease_expires_at=?, updated_at=? WHERE job_id=?",
                (expires, _iso(current), job.job_id),
            )
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        renewed = self.get_scheduler_job(job.job_id)
        assert renewed is not None
        return renewed

    def finish_scheduler_job(
        self, job: SchedulerJob, status: str, failure_class: str = "",
        now: datetime | str | None = None,
    ) -> tuple[SchedulerJob, str | None]:
        if status not in {"succeeded", "failed", "blocked", "cancelled"}:
            raise SchedulerStateConflict(f"invalid terminal job status: {status}")
        current = _now_utc(now)
        timestamp = _iso(current)
        connection = sqlite3.connect(str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        retry_job_id: str | None = None
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM scheduler_jobs WHERE job_id=?", (job.job_id,)).fetchone()
            if (
                row is None or row["status"] != "running"
                or row["lease_owner"] != job.lease_owner
                or row["lease_token"] != job.lease_token
                or int(row["lease_epoch"]) != job.lease_epoch
                or not row["lease_expires_at"]
                or _now_utc(row["lease_expires_at"]) <= current
            ):
                raise SchedulerLeaseConflict("scheduler job lease is stale or expired")
            connection.execute(
                "UPDATE scheduler_jobs SET status=?, lease_owner='', lease_token='', lease_expires_at='', updated_at=? WHERE job_id=?",
                (status, timestamp, job.job_id),
            )
            connection.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE task_id=?", (status, timestamp, job.job_id)
            )
            schedule_row = connection.execute("SELECT * FROM run_schedules WHERE run_id=?", (job.run_id,)).fetchone()
            if schedule_row is None:
                raise SchedulerStateConflict(f"run is not configured: {job.run_id}")
            schedule = self._schedule_from_row(schedule_row)
            if status == "failed" and schedule.state != "cancelled" and int(row["sample_attempt"]) < schedule.max_attempts:
                next_attempt = int(row["sample_attempt"]) + 1
                retry_job_id = self.scheduler_job_id(job.run_id, int(row["sample_id"]), next_attempt, row["kind"])
                connection.execute(
                    """INSERT INTO scheduler_jobs(
                    job_id, run_id, sample_id, sample_attempt, kind, status, priority,
                    payload_sha256, available_at, lease_owner, lease_token, lease_epoch,
                    lease_expires_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, '', '', 0, '', ?, ?)
                    ON CONFLICT(job_id) DO NOTHING""",
                    (retry_job_id, job.run_id, row["sample_id"], next_attempt, row["kind"],
                     row["priority"], row["payload_sha256"], timestamp, timestamp, timestamp),
                )
                connection.execute(
                    """INSERT INTO tasks(task_id, run_id, sample_id, sample_attempt, kind, status,
                    payload_sha256, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?) ON CONFLICT(task_id) DO NOTHING""",
                    (retry_job_id, job.run_id, row["sample_id"], next_attempt, row["kind"],
                     row["payload_sha256"], timestamp, timestamp),
                )
            self._insert_event(connection, self._scheduler_event(
                "scheduler.job.finished", job.run_id, timestamp,
                {"job_id": job.job_id, "status": status, "failure_class": failure_class, "retry_job_id": retry_job_id},
                sample_id=int(row["sample_id"]), sample_attempt=int(row["sample_attempt"]), worker_id=job.lease_owner,
            ))
            if schedule.state == "cancelled":
                running = connection.execute(
                    "SELECT COUNT(*) FROM scheduler_jobs WHERE run_id=? AND status='running'",
                    (job.run_id,),
                ).fetchone()[0]
                if running == 0:
                    connection.execute(
                        "UPDATE runs SET status='cancelled', updated_at=? WHERE run_id=?",
                        (timestamp, job.run_id),
                    )
            finished = self._job_from_row(connection.execute(
                "SELECT * FROM scheduler_jobs WHERE job_id=?", (job.job_id,)
            ).fetchone())
            connection.commit()
            return finished, retry_job_id
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def set_scheduler_state(
        self, run_id: str, state: str, now: datetime | str | None = None
    ) -> RunSchedule:
        if state not in {"running", "paused", "draining", "cancelled"}:
            raise SchedulerStateConflict(f"invalid schedule state: {state}")
        current = _now_utc(now)
        timestamp = _iso(current)
        connection = sqlite3.connect(str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM run_schedules WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise SchedulerStateConflict(f"run is not configured: {run_id}")
            previous = row["state"]
            if state == "running" and previous not in {"paused", "draining"}:
                raise SchedulerStateConflict(f"cannot resume scheduler from {previous}")
            connection.execute("UPDATE run_schedules SET state=?, updated_at=? WHERE run_id=?", (state, timestamp, run_id))
            if state == "cancelled":
                connection.execute(
                    "UPDATE scheduler_jobs SET status='cancelled', updated_at=? WHERE run_id=? AND status='queued'",
                    (timestamp, run_id),
                )
                connection.execute(
                    "UPDATE tasks SET status='cancelled', updated_at=? WHERE run_id=? AND status='pending'",
                    (timestamp, run_id),
                )
                running = connection.execute(
                    "SELECT COUNT(*) FROM scheduler_jobs WHERE run_id=? AND status='running'", (run_id,)
                ).fetchone()[0]
                run_status = "draining" if running else "cancelled"
            else:
                run_status = {"running": "running", "paused": "paused", "draining": "draining"}[state]
            connection.execute("UPDATE runs SET status=?, updated_at=? WHERE run_id=?", (run_status, timestamp, run_id))
            self._insert_event(connection, self._scheduler_event(
                "scheduler.state.changed", run_id, timestamp,
                {"previous": previous, "state": state, "run_status": run_status},
            ))
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        schedule = self.get_schedule(run_id)
        assert schedule is not None
        return schedule

    def scheduler_snapshot(self, run_id: str) -> SchedulerSnapshot:
        schedule = self.get_schedule(run_id)
        if schedule is None:
            raise SchedulerStateConflict(f"run is not configured: {run_id}")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS count FROM scheduler_jobs WHERE run_id=? GROUP BY status",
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

    def append_event(self, event: Event) -> None:
        if not isinstance(event, Event):
            raise RunStoreError("append_event requires Event")
        body = serialize_event(event)
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO events(event_id, run_id, actor, event_type, occurred_at, body)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id, event.context.run_id, event.actor.value,
                    event.event_type, event.occurred_at, body,
                ),
            )
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def acquire_lease(
        self,
        resource_id: str,
        owner_id: str,
        ttl_seconds: float,
        now: datetime | str | None = None,
    ) -> Lease:
        if not resource_id or not owner_id:
            raise LeaseValidationError("lease resource_id and owner_id are required")
        if ttl_seconds <= 0:
            raise LeaseValidationError("lease ttl_seconds must be positive")
        current = _now_utc(now)
        expires = datetime.fromtimestamp(current.timestamp() + ttl_seconds, timezone.utc)
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM leases WHERE resource_id = ?", (resource_id,)
            ).fetchone()
            if existing is not None and _now_utc(existing["expires_at"]) > current:
                raise LeaseConflict(f"lease is active for resource: {resource_id}")
            epoch = int(existing["epoch"]) + 1 if existing is not None else 1
            lease = Lease(
                resource_id=resource_id,
                owner_id=owner_id,
                token=secrets.token_urlsafe(24),
                epoch=epoch,
                expires_at=_iso(expires),
            )
            connection.execute(
                """
                INSERT INTO leases(resource_id, owner_id, token, epoch, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(resource_id) DO UPDATE SET
                  owner_id=excluded.owner_id, token=excluded.token,
                  epoch=excluded.epoch, expires_at=excluded.expires_at
                """,
                (lease.resource_id, lease.owner_id, lease.token, lease.epoch, lease.expires_at),
            )
            connection.commit()
            return lease
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def has_active_lease(
        self, resource_id: str, now: datetime | str | None = None
    ) -> bool:
        current = _now_utc(now)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT expires_at FROM leases WHERE resource_id = ?", (resource_id,)
            ).fetchone()
        return row is not None and _now_utc(row["expires_at"]) > current

    def _validate_lease(
        self,
        connection: sqlite3.Connection,
        state: StageState,
        lease: Lease,
        current: datetime,
    ) -> None:
        if not isinstance(lease, Lease):
            raise LeaseValidationError("stage commit requires a Lease")
        if lease.resource_id != state.stage_execution_id:
            raise LeaseValidationError("lease resource does not match stage execution")
        row = connection.execute(
            "SELECT * FROM leases WHERE resource_id = ?", (lease.resource_id,)
        ).fetchone()
        if row is None:
            raise LeaseValidationError("lease no longer exists")
        if (
            row["owner_id"] != lease.owner_id
            or row["token"] != lease.token
            or int(row["epoch"]) != lease.epoch
        ):
            raise LeaseValidationError("lease token or epoch is stale")
        if _now_utc(row["expires_at"]) <= current:
            raise LeaseValidationError("lease has expired")

    @staticmethod
    def _event_matches_state(event: Event, state: StageState) -> bool:
        context = event.context
        return (
            context.run_id == state.run_id
            and context.sample_id == state.sample_id
            and context.sample_attempt == state.sample_attempt
            and context.stage_execution_id == state.stage_execution_id
            and context.stage_name == state.stage_name
        )

    def commit_stage(
        self,
        event: Event,
        state: StageState,
        lease: Lease,
        now: datetime | str | None = None,
    ) -> None:
        """Commit event, artifacts, and projection atomically with a fenced lease."""
        if not isinstance(event, Event) or not isinstance(state, StageState):
            raise RunStoreError("commit_stage requires Event and StageState")
        if not self._event_matches_state(event, state):
            raise RunStoreError("event context does not match stage state")
        if "stage_state" not in event.payload:
            raise RunStoreError("stage event payload must contain stage_state")
        current = _now_utc(now)
        body = serialize_event(event)
        result_body = (
            canonical_json_bytes(state.result) if state.result is not None else None
        )
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            self._validate_lease(connection, state, lease, current)
            connection.execute(
                """
                INSERT INTO events(event_id, run_id, actor, event_type, occurred_at, body)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id, event.context.run_id, event.actor.value,
                    event.event_type, event.occurred_at, body,
                ),
            )
            for artifact in state.result.artifacts if state.result is not None else ():
                connection.execute(
                    """
                    INSERT INTO artifacts(path, sha256, size, media_type)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(path, sha256) DO UPDATE SET
                      size=excluded.size, media_type=excluded.media_type
                    """,
                    (artifact.path, artifact.sha256, artifact.size, artifact.media_type),
                )
            connection.execute(
                """
                INSERT INTO stage_states(
                  stage_execution_id, run_id, sample_id, sample_attempt, stage_name,
                  input_sha256, status, updated_at, result_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stage_execution_id) DO UPDATE SET
                  run_id=excluded.run_id, sample_id=excluded.sample_id,
                  sample_attempt=excluded.sample_attempt,
                  stage_name=excluded.stage_name,
                  input_sha256=excluded.input_sha256, status=excluded.status,
                  updated_at=excluded.updated_at, result_json=excluded.result_json
                """,
                (
                    state.stage_execution_id, state.run_id, state.sample_id,
                    state.sample_attempt, state.stage_name, state.input_sha256,
                    state.status.value, state.updated_at, result_body,
                ),
            )
            connection.execute(
                "DELETE FROM leases WHERE resource_id = ?", (lease.resource_id,)
            )
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_stage_state(self, stage_execution_id: str) -> Optional[StageState]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM stage_states WHERE stage_execution_id = ?",
                (stage_execution_id,),
            ).fetchone()
        if row is None:
            return None
        return self._stage_from_row(row)

    @staticmethod
    def _stage_from_row(row: sqlite3.Row) -> StageState:
        return StageState(
            stage_execution_id=row["stage_execution_id"],
            run_id=row["run_id"],
            sample_id=row["sample_id"],
            sample_attempt=row["sample_attempt"],
            stage_name=row["stage_name"],
            input_sha256=row["input_sha256"],
            status=StageStatus(row["status"]),
            updated_at=row["updated_at"],
            result=_deserialize_stage_result(row["result_json"]),
        )

    def list_stage_states(self, run_id: str) -> tuple[StageState, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM stage_states WHERE run_id = ? "
                "ORDER BY updated_at, stage_execution_id",
                (run_id,),
            ).fetchall()
        return tuple(self._stage_from_row(row) for row in rows)

    @staticmethod
    def _decode_event(raw: bytes | str) -> Event:
        payload = json.loads(bytes(raw).decode("utf-8"))
        return Event(
            schema_version=payload["schema_version"],
            event_id=payload["event_id"],
            event_type=payload["event_type"],
            actor=EventActor(payload["actor"]),
            occurred_at=payload["occurred_at"],
            context=EventContext(**payload["context"]),
            payload=payload["payload"],
        )

    def get_event(self, event_id: str) -> Optional[Event]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT body FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return None if row is None else self._decode_event(row["body"])

    def list_events(
        self, run_id: str, event_type: str | None = None
    ) -> tuple[Event, ...]:
        with self._connect() as connection:
            if event_type is None:
                rows = connection.execute(
                    "SELECT body FROM events WHERE run_id = ? ORDER BY rowid",
                    (run_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT body FROM events WHERE run_id = ? AND event_type = ? "
                    "ORDER BY rowid",
                    (run_id, event_type),
                ).fetchall()
        return tuple(self._decode_event(row["body"]) for row in rows)

    def replay_stage_projection(self, run_id: str) -> int:
        """Rebuild Stage projection from append-only terminal Stage events."""
        states: dict[str, StageState] = {}
        for event in self.list_events(run_id):
            if event.event_type not in {
                "stage.completed", "stage.failed", "stage.blocked", "stage.infra_deferred"
            }:
                continue
            payload = event.payload.get("stage_state")
            if not isinstance(payload, Mapping):
                raise ProjectionConflict(
                    f"terminal Stage event lacks stage_state: {event.event_id}"
                )
            state = _deserialize_stage_state(payload)
            if (
                state.run_id != event.context.run_id
                or state.stage_execution_id != event.context.stage_execution_id
                or state.stage_name != event.context.stage_name
                or state.sample_attempt != event.context.sample_attempt
            ):
                raise ProjectionConflict(
                    f"event and stage_state identity differ: {event.event_id}"
                )
            previous = states.get(state.stage_execution_id)
            if (
                previous is not None
                and previous != state
                and previous.status == StageStatus.SUCCEEDED
            ):
                raise ProjectionConflict(
                    "succeeded Stage projection cannot be replaced by replay"
                )
            states[state.stage_execution_id] = state

        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        try:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM stage_states WHERE run_id = ?", (run_id,))
            for state in states.values():
                result_body = (
                    canonical_json_bytes(state.result)
                    if state.result is not None
                    else None
                )
                connection.execute(
                    """
                    INSERT INTO stage_states(
                      stage_execution_id, run_id, sample_id, sample_attempt, stage_name,
                      input_sha256, status, updated_at, result_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        state.stage_execution_id, state.run_id, state.sample_id,
                        state.sample_attempt, state.stage_name, state.input_sha256,
                        state.status.value, state.updated_at, result_body,
                    ),
                )
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            self._map_busy(exc)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return len(states)

    def get_artifact(self, path: str, sha256: str) -> Optional[ArtifactRef]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM artifacts WHERE path = ? AND sha256 = ?",
                (path, sha256),
            ).fetchone()
        if row is None:
            return None
        return ArtifactRef(
            path=row["path"], sha256=row["sha256"], size=row["size"],
            media_type=row["media_type"],
        )

    def add_memory_store_reference(
        self,
        memory_store_id: str,
        run_id: str,
        purpose: str,
        active: bool = True,
        now: datetime | str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO memory_store_references(
                  memory_store_id, run_id, purpose, active, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(memory_store_id, run_id, purpose) DO UPDATE SET
                  active=excluded.active
                """,
                (
                    memory_store_id, run_id, purpose, 1 if active else 0,
                    _iso(_now_utc(now)),
                ),
            )
            connection.commit()

    def active_memory_store_references(
        self, memory_store_id: str
    ) -> tuple[tuple[str, str], ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT r.run_id, r.purpose
                FROM memory_store_references r
                JOIN runs run ON run.run_id = r.run_id
                WHERE r.memory_store_id = ? AND r.active = 1
                  AND run.status IN ('pending', 'running', 'paused')
                ORDER BY r.run_id, r.purpose
                """,
                (memory_store_id,),
            ).fetchall()
        return tuple((row["run_id"], row["purpose"]) for row in rows)

    def list_active_memory_store_references(
        self,
    ) -> tuple[tuple[str, str, str], ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT r.memory_store_id, r.run_id, r.purpose
                FROM memory_store_references r
                JOIN runs run ON run.run_id = r.run_id
                WHERE r.active = 1
                  AND run.status IN ('pending', 'running', 'paused')
                ORDER BY r.memory_store_id, r.run_id, r.purpose
                """
            ).fetchall()
        return tuple(
            (row["memory_store_id"], row["run_id"], row["purpose"])
            for row in rows
        )
