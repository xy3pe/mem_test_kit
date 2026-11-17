"""Persistent same-run turn checkpoints stored beside the RunStore projection."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from ..contracts.governance import (
    TurnCheckpoint,
    TurnCheckpointKey,
    TurnCheckpointStatus,
)
from .run_store import RunStore


_SQLITE_TIMEOUT_SECONDS = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30_000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS turn_checkpoints (
    checkpoint_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    method_fingerprint TEXT NOT NULL,
    memory_store_id TEXT NOT NULL,
    stage_input_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    affected_query_ids_json TEXT NOT NULL,
    error_class TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(run_id, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS turn_checkpoints_by_store
  ON turn_checkpoints(memory_store_id, status, turn_id);
"""


class TurnCheckpointError(RuntimeError):
    """Turn checkpoint state transition or persistence failed."""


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


class TurnCheckpointStore:
    def __init__(self, run_store: RunStore) -> None:
        self.run_store = run_store
        self.database_path = Path(run_store.database_path)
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
        connection = sqlite3.connect(
            str(self.database_path), timeout=_SQLITE_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        return connection

    @staticmethod
    def _from_row(row: sqlite3.Row) -> TurnCheckpoint:
        return TurnCheckpoint(
            key=TurnCheckpointKey(
                turn_id=row["turn_id"],
                method_fingerprint=row["method_fingerprint"],
                memory_store_id=row["memory_store_id"],
                stage_input_hash=row["stage_input_hash"],
            ),
            status=TurnCheckpointStatus(row["status"]),
            updated_at=row["updated_at"],
            session_id=row["session_id"],
            affected_query_ids=tuple(json.loads(row["affected_query_ids_json"])),
            error_class=row["error_class"],
        )

    def get(
        self, run_id: str, key: TurnCheckpointKey
    ) -> TurnCheckpoint | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
            return None if row is None else self._from_row(row)
        finally:
            connection.close()

    def begin(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        session_id: str = "",
        affected_query_ids: tuple[str, ...] = (),
        now: datetime | str | None = None,
    ) -> TurnCheckpoint:
        timestamp = _iso(_now_utc(now))
        encoded_queries = json.dumps(
            list(affected_query_ids), ensure_ascii=True, separators=(",", ":")
        )
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT run_id FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if run is None:
                raise TurnCheckpointError(f"unknown run: {run_id}")
            row = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO turn_checkpoints(
                      checkpoint_id, run_id, turn_id, method_fingerprint,
                      memory_store_id, stage_input_hash, status, session_id,
                      affected_query_ids_json, error_class, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, '', ?)
                    """,
                    (
                        key.checkpoint_id,
                        run_id,
                        key.turn_id,
                        key.method_fingerprint,
                        key.memory_store_id,
                        key.stage_input_hash,
                        session_id,
                        encoded_queries,
                        timestamp,
                    ),
                )
            else:
                if row["run_id"] != run_id:
                    raise TurnCheckpointError("turn checkpoint belongs to another run")
                if row["status"] == TurnCheckpointStatus.COMPLETED.value:
                    existing = self._from_row(row)
                    if (
                        existing.session_id != session_id
                        or existing.affected_query_ids != affected_query_ids
                    ):
                        raise TurnCheckpointError(
                            "completed turn checkpoint metadata differs"
                        )
                    connection.commit()
                    return existing
                connection.execute(
                    """
                    UPDATE turn_checkpoints
                    SET status='pending', session_id=?, affected_query_ids_json=?,
                        error_class='', updated_at=?
                    WHERE run_id=? AND checkpoint_id=?
                    """,
                    (session_id, encoded_queries, timestamp, run_id, key.checkpoint_id),
                )
            row = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
            connection.commit()
            return self._from_row(row)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def complete(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        now: datetime | str | None = None,
    ) -> TurnCheckpoint:
        return self._transition(
            run_id,
            key,
            target=TurnCheckpointStatus.COMPLETED,
            now=now,
        )

    def fail(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        error_class: str,
        blocked: bool = False,
        now: datetime | str | None = None,
    ) -> TurnCheckpoint:
        if not error_class:
            raise TurnCheckpointError("error_class is required")
        return self._transition(
            run_id,
            key,
            target=(
                TurnCheckpointStatus.BLOCKED
                if blocked
                else TurnCheckpointStatus.FAILED
            ),
            error_class=error_class,
            now=now,
        )

    def _transition(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        target: TurnCheckpointStatus,
        error_class: str = "",
        now: datetime | str | None = None,
    ) -> TurnCheckpoint:
        timestamp = _iso(_now_utc(now))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
            if row is None:
                raise TurnCheckpointError("turn checkpoint has not been started")
            if row["status"] == TurnCheckpointStatus.COMPLETED.value:
                if target is TurnCheckpointStatus.COMPLETED:
                    connection.commit()
                    return self._from_row(row)
                raise TurnCheckpointError("completed turn checkpoint is immutable")
            if row["status"] != TurnCheckpointStatus.PENDING.value:
                raise TurnCheckpointError(
                    f"cannot transition turn checkpoint from {row['status']} to {target.value}"
                )
            connection.execute(
                """
                UPDATE turn_checkpoints
                SET status=?, error_class=?, updated_at=?
                WHERE run_id=? AND checkpoint_id=?
                """,
                (target.value, error_class, timestamp, run_id, key.checkpoint_id),
            )
            updated = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
            connection.commit()
            return self._from_row(updated)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def is_completed(self, run_id: str, key: TurnCheckpointKey) -> bool:
        checkpoint = self.get(run_id, key)
        return (
            checkpoint is not None
            and checkpoint.status is TurnCheckpointStatus.COMPLETED
        )

    def list_for_store(self, memory_store_id: str) -> tuple[TurnCheckpoint, ...]:
        if not memory_store_id:
            raise TurnCheckpointError("memory_store_id is required")
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE memory_store_id=? "
                "ORDER BY turn_id, stage_input_hash",
                (memory_store_id,),
            ).fetchall()
            return tuple(self._from_row(row) for row in rows)
        finally:
            connection.close()


__all__ = ["TurnCheckpointError", "TurnCheckpointStore"]
