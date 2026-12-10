"""Persistent same-run turn checkpoints stored beside the RunStore projection."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.governance import (
    TurnCheckpoint,
    TurnCheckpointKey,
    TurnCheckpointStatus,
)
from mem_eval.storage.run_store import RunStore
from mem_eval.storage.schema import (
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_TIMEOUT_SECONDS,
    connect_sqlite,
    iso_utc,
    now_utc,
    write_transaction,
)

_TURN_CHECKPOINT_SCHEMA = """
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


class TurnCheckpointStore:
    """SQLite-backed per-run turn checkpoint persistence."""

    def __init__(self, run_store: RunStore) -> None:
        self.run_store = run_store
        self.database_path = Path(run_store.database_path)
        connection = sqlite3.connect(str(self.database_path), timeout=SQLITE_TIMEOUT_SECONDS)
        try:
            connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_TURN_CHECKPOINT_SCHEMA)
            connection.commit()
        finally:
            connection.close()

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

    def get(self, run_id: str, key: TurnCheckpointKey) -> TurnCheckpoint | None:
        with connect_sqlite(self.database_path) as connection:
            row = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
        return None if row is None else self._from_row(row)

    def begin(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        session_id: str = "",
        **options: Any,
    ) -> TurnCheckpoint:
        affected_query_ids: tuple[str, ...] = tuple(options.pop("affected_query_ids", ()))
        now = options.pop("now", None)
        if options:
            raise TurnCheckpointError(f"unexpected begin options: {sorted(options)}")
        timestamp = iso_utc(now_utc(now))
        encoded_queries = json.dumps(
            list(affected_query_ids), ensure_ascii=True, separators=(",", ":")
        )
        with write_transaction(self.database_path) as connection:
            run = connection.execute("SELECT run_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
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
                if row["status"] == TurnCheckpointStatus.COMPLETED.value:
                    existing = self._from_row(row)
                    if (
                        existing.session_id != session_id
                        or existing.affected_query_ids != affected_query_ids
                    ):
                        raise TurnCheckpointError("completed turn checkpoint metadata differs")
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
            updated = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
            return self._from_row(updated)

    def complete(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        now: datetime | str | None = None,
    ) -> TurnCheckpoint:
        return self._transition(run_id, key, target=TurnCheckpointStatus.COMPLETED, now=now)

    def fail(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        error_class: str,
        **options: Any,
    ) -> TurnCheckpoint:
        blocked = bool(options.pop("blocked", False))
        now = options.pop("now", None)
        if options:
            raise TurnCheckpointError(f"unexpected fail options: {sorted(options)}")
        if not error_class:
            raise TurnCheckpointError("error_class is required")
        target = TurnCheckpointStatus.BLOCKED if blocked else TurnCheckpointStatus.FAILED
        return self._transition(run_id, key, target=target, error_class=error_class, now=now)

    def _transition(
        self,
        run_id: str,
        key: TurnCheckpointKey,
        *,
        target: TurnCheckpointStatus,
        **options: Any,
    ) -> TurnCheckpoint:
        error_class = str(options.pop("error_class", ""))
        now = options.pop("now", None)
        timestamp = iso_utc(now_utc(now))
        with write_transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE run_id=? AND checkpoint_id=?",
                (run_id, key.checkpoint_id),
            ).fetchone()
            if row is None:
                raise TurnCheckpointError("turn checkpoint has not been started")
            if row["status"] == TurnCheckpointStatus.COMPLETED.value:
                if target is TurnCheckpointStatus.COMPLETED:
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
            return self._from_row(updated)

    def is_completed(self, run_id: str, key: TurnCheckpointKey) -> bool:
        checkpoint = self.get(run_id, key)
        return checkpoint is not None and checkpoint.status is TurnCheckpointStatus.COMPLETED

    def list_for_store(self, memory_store_id: str) -> tuple[TurnCheckpoint, ...]:
        if not memory_store_id:
            raise TurnCheckpointError("memory_store_id is required")
        with connect_sqlite(self.database_path) as connection:
            rows = connection.execute(
                "SELECT * FROM turn_checkpoints WHERE memory_store_id=? "
                "ORDER BY turn_id, stage_input_hash",
                (memory_store_id,),
            ).fetchall()
        return tuple(self._from_row(row) for row in rows)


__all__ = ["TurnCheckpointError", "TurnCheckpointStore"]
