"""SQLite RunStore schema, PRAGMA user_version, WAL connections, errors, and record models."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1
SQLITE_TIMEOUT_SECONDS = 30.0
SQLITE_BUSY_TIMEOUT_MS = 30_000

RUN_STATUSES = frozenset(
    {"pending", "running", "draining", "completed", "failed", "paused", "cancelled"}
)
TASK_STATUSES = frozenset(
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
        return self.status in {"succeeded", "failed", "blocked", "cancelled"}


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
        return self.schedule.state == "draining" and self.queued == 0 and self.running == 0

    @property
    def state(self) -> str:
        return self.schedule.state

    @property
    def max_workers(self) -> int:
        return self.schedule.max_workers


RUN_STORE_SCHEMA = """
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


def now_utc(value: datetime | str | None = None) -> datetime:
    """Return a timezone-aware UTC datetime from None, ISO string, or datetime."""
    if value is None:
        return datetime.now(UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso_utc(instant: datetime) -> str:
    """Format a UTC datetime with microsecond precision."""
    return instant.isoformat(timespec="microseconds")


def map_sqlite_busy(error: sqlite3.OperationalError) -> None:
    """Raise LeaseConflict when SQLite reports a locked/busy write transaction."""
    message = str(error).lower()
    if "locked" in message or "busy" in message:
        raise LeaseConflict(f"SQLite write transaction unavailable: {error}") from error
    raise error


@contextmanager
def connect_sqlite(
    database_path: Path,
    *,
    read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Open a configured SQLite connection with row_factory, foreign_keys, and busy_timeout."""
    if read_only:
        connection = sqlite3.connect(
            f"{database_path.as_uri()}?mode=ro",
            uri=True,
            timeout=SQLITE_TIMEOUT_SECONDS,
        )
    else:
        connection = sqlite3.connect(str(database_path), timeout=SQLITE_TIMEOUT_SECONDS)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        if read_only:
            connection.execute("PRAGMA query_only=ON")
        yield connection
    finally:
        connection.close()


@contextmanager
def write_transaction(database_path: Path) -> Iterator[sqlite3.Connection]:
    """Execute a ``BEGIN IMMEDIATE`` write transaction, mapping lock contention cleanly."""
    connection = sqlite3.connect(str(database_path), timeout=SQLITE_TIMEOUT_SECONDS)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except sqlite3.OperationalError as exc:
        connection.rollback()
        map_sqlite_busy(exc)
        raise
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_run_store_schema(database_path: Path) -> None:
    """Initialize WAL mode, busy_timeout, RunStore schema, and explicit PRAGMA user_version."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(database_path), timeout=SQLITE_TIMEOUT_SECONDS)
    try:
        connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(RUN_STORE_SCHEMA)
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        connection.commit()
    finally:
        connection.close()


__all__ = [
    "RUN_STATUSES",
    "RUN_STORE_SCHEMA",
    "SCHEMA_VERSION",
    "SQLITE_BUSY_TIMEOUT_MS",
    "SQLITE_TIMEOUT_SECONDS",
    "TASK_STATUSES",
    "LeaseConflict",
    "LeaseValidationError",
    "ProjectionConflict",
    "RunRecord",
    "RunSchedule",
    "RunStoreError",
    "SchedulerJob",
    "SchedulerLeaseConflict",
    "SchedulerQueueFull",
    "SchedulerSnapshot",
    "SchedulerStateConflict",
    "TaskRecord",
    "connect_sqlite",
    "init_run_store_schema",
    "iso_utc",
    "map_sqlite_busy",
    "now_utc",
    "write_transaction",
]
