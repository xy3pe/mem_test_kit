"""Fenced resource lease repository backed by the RunStore SQLite database."""

from __future__ import annotations

import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from mem_eval.common.contracts.specs import Lease, StageState
from mem_eval.storage.schema import (
    LeaseConflict,
    LeaseValidationError,
    connect_sqlite,
    iso_utc,
    now_utc,
    write_transaction,
)


class LeaseRepository:
    """Acquire, inspect, validate, and release epoch-fenced SQLite leases."""

    def __init__(self, database_path: Path, *, read_only: bool = False) -> None:
        self.database_path = database_path
        self._read_only = read_only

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
        current = now_utc(now)
        expires = datetime.fromtimestamp(current.timestamp() + ttl_seconds, UTC)
        with write_transaction(self.database_path) as connection:
            existing = connection.execute(
                "SELECT * FROM leases WHERE resource_id = ?", (resource_id,)
            ).fetchone()
            if existing is not None and now_utc(existing["expires_at"]) > current:
                raise LeaseConflict(f"lease is active for resource: {resource_id}")
            epoch = int(existing["epoch"]) + 1 if existing is not None else 1
            lease = Lease(
                resource_id=resource_id,
                owner_id=owner_id,
                token=secrets.token_urlsafe(24),
                epoch=epoch,
                expires_at=iso_utc(expires),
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
        return lease

    def has_active_lease(self, resource_id: str, now: datetime | str | None = None) -> bool:
        current = now_utc(now)
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                "SELECT expires_at FROM leases WHERE resource_id = ?", (resource_id,)
            ).fetchone()
        return row is not None and now_utc(row["expires_at"]) > current

    @staticmethod
    def validate_stage_lease(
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
        if now_utc(row["expires_at"]) <= current:
            raise LeaseValidationError("lease has expired")

    @staticmethod
    def release_lease(connection: sqlite3.Connection, resource_id: str) -> None:
        connection.execute("DELETE FROM leases WHERE resource_id = ?", (resource_id,))


__all__ = ["LeaseRepository"]
