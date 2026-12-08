"""Persistent history/query dependency jobs stored beside the RunStore projection."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..contracts.benchmark import SelectedBenchmarkBundle
from ..contracts.specs import canonical_sha256
from .run_store import RunStore


_SQLITE_TIMEOUT_SECONDS = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30_000
_JOB_STATUSES = frozenset(
    {"queued", "running", "succeeded", "failed", "blocked", "cancelled"}
)
_JOB_KINDS = frozenset({"history_build", "query_eval"})
_SCHEMA = """
CREATE TABLE IF NOT EXISTS evaluation_jobs (
    job_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    history_id TEXT NOT NULL,
    query_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_token TEXT NOT NULL DEFAULT '',
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    lease_expires_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, kind, history_id, query_id)
);
CREATE INDEX IF NOT EXISTS evaluation_jobs_ready
  ON evaluation_jobs(run_id, status, kind, created_at, job_id);
"""


class EvaluationJobError(RuntimeError):
    """Evaluation job persistence or lease validation failed."""


@dataclass(frozen=True)
class EvaluationJob:
    job_id: str
    run_id: str
    kind: str
    history_id: str
    query_id: str
    status: str
    payload_sha256: str
    lease_owner: str
    lease_token: str
    lease_epoch: int
    lease_expires_at: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class EvaluationJobSnapshot:
    queued: int
    running: int
    succeeded: int
    failed: int
    blocked: int
    cancelled: int

    @property
    def terminal(self) -> bool:
        return self.queued == 0 and self.running == 0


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


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


class EvaluationJobStore:
    def __init__(self, run_store: RunStore, *, read_only: bool = False) -> None:
        self.run_store = run_store
        self.database_path = Path(run_store.database_path)
        self.read_only = read_only
        if read_only:
            return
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

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            connection = sqlite3.connect(
                self.database_path.as_uri() + "?mode=ro",
                uri=True,
                timeout=_SQLITE_TIMEOUT_SECONDS,
            )
            connection.execute("PRAGMA query_only=ON")
        else:
            connection = sqlite3.connect(
                str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
            )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        return connection

    @staticmethod
    def job_id(run_id: str, kind: str, history_id: str, query_id: str = "") -> str:
        return canonical_sha256(
            {
                "schema_version": 1,
                "run_id": run_id,
                "kind": kind,
                "history_id": history_id,
                "query_id": query_id,
            }
        )

    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> EvaluationJob:
        return EvaluationJob(**dict(row))

    def enqueue_bundle(
        self,
        run_id: str,
        bundle: SelectedBenchmarkBundle,
        *,
        now: datetime | str | None = None,
    ) -> int:
        timestamp = _iso(_now_utc(now))
        created = 0
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT run_id FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if run is None:
                raise EvaluationJobError(f"unknown run: {run_id}")
            for history in bundle.histories:
                job_id = self.job_id(run_id, "history_build", history.history_id)
                payload = canonical_sha256(history)
                existing = connection.execute(
                    "SELECT payload_sha256 FROM evaluation_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if existing is not None:
                    if existing["payload_sha256"] != payload:
                        raise EvaluationJobError(
                            f"history job payload differs: {history.history_id}"
                        )
                    continue
                connection.execute(
                    """
                    INSERT INTO evaluation_jobs(
                      job_id, run_id, kind, history_id, query_id, status,
                      payload_sha256, created_at, updated_at
                    ) VALUES (?, ?, 'history_build', ?, '', 'queued', ?, ?, ?)
                    """,
                    (job_id, run_id, history.history_id, payload, timestamp, timestamp),
                )
                created += 1
            for query in bundle.queries:
                job_id = self.job_id(
                    run_id, "query_eval", query.history_id, query.query_id
                )
                payload = canonical_sha256(query)
                existing = connection.execute(
                    "SELECT payload_sha256 FROM evaluation_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if existing is not None:
                    if existing["payload_sha256"] != payload:
                        raise EvaluationJobError(
                            f"query job payload differs: {query.query_id}"
                        )
                    continue
                connection.execute(
                    """
                    INSERT INTO evaluation_jobs(
                      job_id, run_id, kind, history_id, query_id, status,
                      payload_sha256, created_at, updated_at
                    ) VALUES (?, ?, 'query_eval', ?, ?, 'queued', ?, ?, ?)
                    """,
                    (
                        job_id,
                        run_id,
                        query.history_id,
                        query.query_id,
                        payload,
                        timestamp,
                        timestamp,
                    ),
                )
                created += 1
            connection.commit()
            return created
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def list_jobs(self, run_id: str, status: str | None = None) -> tuple[EvaluationJob, ...]:
        if status is not None and status not in _JOB_STATUSES:
            raise EvaluationJobError(f"unknown job status: {status}")
        connection = self._connect()
        try:
            if status is None:
                rows = connection.execute(
                    "SELECT * FROM evaluation_jobs WHERE run_id=? "
                    "ORDER BY created_at, kind, history_id, query_id, job_id",
                    (run_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM evaluation_jobs WHERE run_id=? AND status=? "
                    "ORDER BY created_at, kind, history_id, query_id, job_id",
                    (run_id, status),
                ).fetchall()
            return tuple(self._job_from_row(row) for row in rows)
        finally:
            connection.close()

    def snapshot(self, run_id: str) -> EvaluationJobSnapshot:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS count FROM evaluation_jobs "
                "WHERE run_id=? GROUP BY status",
                (run_id,),
            ).fetchall()
            counts = {row["status"]: int(row["count"]) for row in rows}
            return EvaluationJobSnapshot(
                queued=counts.get("queued", 0),
                running=counts.get("running", 0),
                succeeded=counts.get("succeeded", 0),
                failed=counts.get("failed", 0),
                blocked=counts.get("blocked", 0),
                cancelled=counts.get("cancelled", 0),
            )
        finally:
            connection.close()

    def mark_history_reused_succeeded(
        self,
        run_id: str,
        history_id: str,
        *,
        now: datetime | str | None = None,
    ) -> bool:
        """Atomically mark a queued history_build job succeeded after read-only snapshot reuse."""
        job_id = self.job_id(run_id, "history_build", history_id)
        timestamp = _iso(_now_utc(now))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE evaluation_jobs
                SET status='succeeded', lease_owner='history-store-reuse',
                    lease_token='', lease_expires_at='', updated_at=?
                WHERE job_id=? AND run_id=? AND kind='history_build' AND status='queued'
                """,
                (timestamp, job_id, run_id),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def is_history_settled(self, run_id: str, history_id: str) -> bool:
        """Return True once history_build succeeded and no jobs remain queued/running."""
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT
                  SUM(CASE WHEN kind='history_build' AND status='succeeded' THEN 1 ELSE 0 END) AS built,
                  SUM(CASE WHEN status IN ('queued', 'running') THEN 1 ELSE 0 END) AS pending
                FROM evaluation_jobs
                WHERE run_id=? AND history_id=?
                """,
                (run_id, history_id),
            ).fetchone()
            if row is None:
                return False
            return int(row["built"] or 0) > 0 and int(row["pending"] or 0) == 0
        finally:
            connection.close()

    def claim(
        self,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        *,
        now: datetime | str | None = None,
    ) -> EvaluationJob | None:
        if not worker_id or lease_seconds <= 0:
            raise EvaluationJobError("worker id and positive lease are required")
        current = _now_utc(now)
        timestamp = _iso(current)
        expires = _iso(datetime.fromtimestamp(current.timestamp() + lease_seconds, timezone.utc))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._recover_expired_connection(connection, run_id, current)
            row = connection.execute(
                """
                SELECT job.* FROM evaluation_jobs AS job
                WHERE job.run_id=? AND job.status='queued'
                  AND (
                    job.kind='history_build'
                    OR EXISTS (
                      SELECT 1 FROM evaluation_jobs AS dep
                      WHERE dep.run_id=job.run_id
                        AND dep.kind='history_build'
                        AND dep.history_id=job.history_id
                        AND dep.status='succeeded'
                    )
                  )
                  AND (
                    job.kind='history_build'
                    OR NOT EXISTS (
                      SELECT 1 FROM evaluation_jobs AS live
                      WHERE live.run_id=job.run_id
                        AND live.kind='query_eval'
                        AND live.history_id=job.history_id
                        AND live.status='running'
                    )
                  )
                ORDER BY
                  CASE job.kind WHEN 'query_eval' THEN 0 ELSE 1 END,
                  job.history_id, job.query_id, job.job_id
                LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            epoch = int(row["lease_epoch"]) + 1
            token = secrets.token_urlsafe(24)
            connection.execute(
                """
                UPDATE evaluation_jobs
                SET status='running', lease_owner=?, lease_token=?, lease_epoch=?,
                    lease_expires_at=?, updated_at=?
                WHERE job_id=? AND status='queued'
                """,
                (worker_id, token, epoch, expires, timestamp, row["job_id"]),
            )
            claimed = connection.execute(
                "SELECT * FROM evaluation_jobs WHERE job_id=?", (row["job_id"],)
            ).fetchone()
            connection.commit()
            return self._job_from_row(claimed)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _recover_expired_connection(
        self, connection: sqlite3.Connection, run_id: str, current: datetime
    ) -> int:
        rows = connection.execute(
            "SELECT * FROM evaluation_jobs WHERE run_id=? AND status='running'",
            (run_id,),
        ).fetchall()
        recovered = 0
        timestamp = _iso(current)
        for row in rows:
            if row["lease_expires_at"] and _now_utc(row["lease_expires_at"]) > current:
                continue
            connection.execute(
                "UPDATE evaluation_jobs SET status='queued', lease_owner='', lease_token='', "
                "lease_expires_at='', updated_at=? WHERE job_id=?",
                (timestamp, row["job_id"]),
            )
            recovered += 1
        return recovered

    def recover_expired(
        self, run_id: str, *, now: datetime | str | None = None
    ) -> int:
        current = _now_utc(now)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            recovered = self._recover_expired_connection(connection, run_id, current)
            connection.commit()
            return recovered
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def renew(
        self,
        job: EvaluationJob,
        lease_seconds: float,
        *,
        now: datetime | str | None = None,
    ) -> EvaluationJob:
        if lease_seconds <= 0:
            raise EvaluationJobError("positive lease is required")
        current = _now_utc(now)
        expires = _iso(datetime.fromtimestamp(current.timestamp() + lease_seconds, timezone.utc))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM evaluation_jobs WHERE job_id=?", (job.job_id,)
            ).fetchone()
            if (
                row is None
                or row["status"] != "running"
                or row["lease_owner"] != job.lease_owner
                or row["lease_token"] != job.lease_token
                or int(row["lease_epoch"]) != job.lease_epoch
                or _now_utc(row["lease_expires_at"]) <= current
            ):
                raise EvaluationJobError("evaluation job lease is stale or expired")
            connection.execute(
                "UPDATE evaluation_jobs SET lease_expires_at=?, updated_at=? WHERE job_id=?",
                (expires, _iso(current), job.job_id),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return self._get(job.job_id)

    def finish(
        self,
        job: EvaluationJob,
        status: str,
        *,
        now: datetime | str | None = None,
    ) -> EvaluationJob:
        if status not in {"succeeded", "failed", "blocked", "cancelled"}:
            raise EvaluationJobError(f"invalid terminal status: {status}")
        current = _now_utc(now)
        timestamp = _iso(current)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM evaluation_jobs WHERE job_id=?", (job.job_id,)
            ).fetchone()
            if (
                row is None
                or row["status"] != "running"
                or row["lease_owner"] != job.lease_owner
                or row["lease_token"] != job.lease_token
                or int(row["lease_epoch"]) != job.lease_epoch
                or _now_utc(row["lease_expires_at"]) <= current
            ):
                raise EvaluationJobError("evaluation job lease is stale or expired")
            connection.execute(
                "UPDATE evaluation_jobs SET status=?, lease_owner='', lease_token='', "
                "lease_expires_at='', updated_at=? WHERE job_id=?",
                (status, timestamp, job.job_id),
            )
            if row["kind"] == "history_build" and status in {"failed", "blocked", "cancelled"}:
                connection.execute(
                    "UPDATE evaluation_jobs SET status='blocked', updated_at=? "
                    "WHERE run_id=? AND kind='query_eval' AND history_id=? "
                    "AND status='queued'",
                    (timestamp, job.run_id, job.history_id),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return self._get(job.job_id)

    def _get(self, job_id: str) -> EvaluationJob:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM evaluation_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                raise EvaluationJobError(f"unknown evaluation job: {job_id}")
            return self._job_from_row(row)
        finally:
            connection.close()


    def requeue_failed_history(
        self,
        run_id: str,
        history_id: str,
        *,
        now: datetime | str | None = None,
    ) -> int:
        current = _now_utc(now)
        timestamp = _iso(current)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            failed = connection.execute(
                "SELECT job_id FROM evaluation_jobs WHERE run_id=? "
                "AND kind='history_build' AND history_id=? AND status='failed'",
                (run_id, history_id),
            ).fetchone()
            if failed is None:
                raise EvaluationJobError("failed history job not found")
            active = connection.execute(
                "SELECT COUNT(*) FROM evaluation_jobs WHERE run_id=? "
                "AND history_id=? AND status IN ('queued', 'running')",
                (run_id, history_id),
            ).fetchone()[0]
            if int(active) != 0:
                raise EvaluationJobError("history job already has active work")
            queries = connection.execute(
                "UPDATE evaluation_jobs SET status='queued', lease_owner='', lease_token='', "
                "lease_epoch=lease_epoch+1, lease_expires_at='', updated_at=? "
                "WHERE run_id=? AND kind='query_eval' AND history_id=? "
                "AND status='blocked'",
                (timestamp, run_id, history_id),
            ).rowcount
            connection.execute(
                "UPDATE evaluation_jobs SET status='queued', lease_owner='', lease_token='', "
                "lease_epoch=lease_epoch+1, lease_expires_at='', updated_at=? "
                "WHERE job_id=? AND status='failed'",
                (timestamp, failed["job_id"]),
            )
            connection.commit()
            return 1 + int(queries)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


    def requeue_failed_query(
        self,
        job: EvaluationJob,
        failure_class: str,
        *,
        recovery_evidence: Mapping[str, object] | None = None,
        now: datetime | str | None = None,
    ) -> None:
        timestamp = _iso(_now_utc(now))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT status FROM runs WHERE run_id=?", (job.run_id,)
            ).fetchone()
            if run is None or run["status"] != "failed":
                raise EvaluationJobError("query retry requires a failed terminal run")
            changed = connection.execute(
                """
                UPDATE evaluation_jobs
                SET status='queued', lease_epoch=lease_epoch+1, updated_at=?
                WHERE job_id=? AND run_id=? AND kind='query_eval'
                  AND status='failed' AND lease_epoch=? AND payload_sha256=?
                  AND EXISTS (
                    SELECT 1 FROM evaluation_jobs AS dep
                    WHERE dep.run_id=evaluation_jobs.run_id
                      AND dep.history_id=evaluation_jobs.history_id
                      AND dep.kind='history_build' AND dep.status='succeeded'
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM evaluation_jobs AS live
                    WHERE live.run_id=evaluation_jobs.run_id AND live.status='running'
                  )
                """,
                (timestamp, job.job_id, job.run_id, job.lease_epoch, job.payload_sha256),
            ).rowcount
            if changed != 1:
                raise EvaluationJobError("query is no longer eligible for retry")
            RunStore._insert_event(connection, RunStore._scheduler_event(
                "canonical.query.requeued", job.run_id, timestamp,
                {"job_id": job.job_id, "query_id": job.query_id,
                 "failed_lease_epoch": job.lease_epoch, "failure_class": failure_class,
                 **({"recovery": dict(recovery_evidence)} if recovery_evidence else {})},
            ))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


__all__ = [
    "EvaluationJob",
    "EvaluationJobError",
    "EvaluationJobSnapshot",
    "EvaluationJobStore",
]
