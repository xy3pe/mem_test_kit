"""Run, task, and memory-store reference repository backed by RunStore SQLite."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.storage.schema import (
    RUN_STATUSES,
    TASK_STATUSES,
    ProjectionConflict,
    RunRecord,
    RunStoreError,
    TaskRecord,
    connect_sqlite,
    iso_utc,
    now_utc,
    write_transaction,
)


@dataclass(frozen=True)
class RunRegistration:
    run_id: str
    method_fingerprint: str
    deployment_id: str
    attempt_id: str
    status: str = "running"
    now: datetime | str | None = None


@dataclass(frozen=True)
class TaskRegistration:
    task_id: str
    run_id: str
    sample_id: int
    sample_attempt: int
    kind: str
    payload_sha256: str
    status: str = "pending"
    now: datetime | str | None = None


class TaskRepository:
    """Repository for ``runs``, ``tasks``, and ``memory_store_references`` tables."""

    def __init__(self, database_path: Path, *, read_only: bool = False) -> None:
        self.database_path = database_path
        self._read_only = read_only

    def register_run(self, spec: RunRegistration) -> RunRecord:
        if not all((spec.run_id, spec.method_fingerprint, spec.deployment_id, spec.attempt_id)):
            raise RunStoreError("run registration fields are required")
        if spec.status not in RUN_STATUSES:
            raise RunStoreError(f"invalid run status: {spec.status}")
        timestamp = iso_utc(now_utc(spec.now))
        with write_transaction(self.database_path) as connection:
            existing = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (spec.run_id,)
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO runs(
                      run_id, status, method_fingerprint, deployment_id,
                      attempt_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        spec.run_id,
                        spec.status,
                        spec.method_fingerprint,
                        spec.deployment_id,
                        spec.attempt_id,
                        timestamp,
                        timestamp,
                    ),
                )
            else:
                if (
                    existing["method_fingerprint"] != spec.method_fingerprint
                    or existing["deployment_id"] != spec.deployment_id
                    or existing["attempt_id"] != spec.attempt_id
                ):
                    raise ProjectionConflict("run identity differs from existing record")
                connection.execute(
                    "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (spec.status, timestamp, spec.run_id),
                )
        run = self.get_run(spec.run_id)
        if run is None:
            raise RunStoreError(f"failed to read registered run: {spec.run_id}")
        return run

    def set_run_status(
        self,
        run_id: str,
        status: str,
        now: datetime | str | None = None,
    ) -> None:
        if status not in RUN_STATUSES:
            raise RunStoreError(f"invalid run status: {status}")
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            cursor = connection.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (status, iso_utc(now_utc(now)), run_id),
            )
            if cursor.rowcount != 1:
                raise RunStoreError(f"unknown run: {run_id}")
            connection.commit()

    def get_run(self, run_id: str) -> RunRecord | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else RunRecord(**dict(row))

    def list_runs(self, status: str | None = None) -> tuple[RunRecord, ...]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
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

    def register_task(self, spec: TaskRegistration) -> TaskRecord:
        if spec.status not in TASK_STATUSES:
            raise RunStoreError(f"invalid task status: {spec.status}")
        timestamp = iso_utc(now_utc(spec.now))
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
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
                    spec.task_id,
                    spec.run_id,
                    spec.sample_id,
                    spec.sample_attempt,
                    spec.kind,
                    spec.status,
                    spec.payload_sha256,
                    timestamp,
                    timestamp,
                ),
            )
            connection.commit()
        task = self.get_task(spec.task_id)
        if task is None:
            raise RunStoreError(f"failed to read registered task: {spec.task_id}")
        return task

    def set_task_status(
        self,
        task_id: str,
        status: str,
        now: datetime | str | None = None,
    ) -> None:
        if status not in TASK_STATUSES:
            raise RunStoreError(f"invalid task status: {status}")
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            cursor = connection.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                (status, iso_utc(now_utc(now)), task_id),
            )
            if cursor.rowcount != 1:
                raise RunStoreError(f"unknown task: {task_id}")
            connection.commit()

    def get_task(self, task_id: str) -> TaskRecord | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return None if row is None else TaskRecord(**dict(row))

    def list_tasks(self, run_id: str, status: str | None = None) -> tuple[TaskRecord, ...]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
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

    def add_memory_store_reference(
        self,
        memory_store_id: str,
        run_id: str,
        purpose: str,
        **options: Any,
    ) -> None:
        active = bool(options.pop("active", True))
        now = options.pop("now", None)
        if options:
            raise RunStoreError(f"unexpected options: {sorted(options)}")
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            connection.execute(
                """
                INSERT INTO memory_store_references(
                  memory_store_id, run_id, purpose, active, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(memory_store_id, run_id, purpose) DO UPDATE SET
                  active=excluded.active
                """,
                (memory_store_id, run_id, purpose, 1 if active else 0, iso_utc(now_utc(now))),
            )
            connection.commit()

    def active_memory_store_references(self, memory_store_id: str) -> tuple[tuple[str, str], ...]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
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

    def list_active_memory_store_references(self) -> tuple[tuple[str, str, str], ...]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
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
        return tuple((row["memory_store_id"], row["run_id"], row["purpose"]) for row in rows)


__all__ = ["RunRegistration", "TaskRegistration", "TaskRepository"]
