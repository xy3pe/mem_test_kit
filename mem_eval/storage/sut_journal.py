"""Durable service receipts, provenance, and observations for native SUT stores."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mem_eval.storage.schema import SQLITE_BUSY_TIMEOUT_MS, SQLITE_TIMEOUT_SECONDS

_JOURNAL_SCHEMA_VERSION = 1
_JOURNAL_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS stores (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    identity TEXT NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'accepted'
);
CREATE TABLE IF NOT EXISTS receipts (
    store_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    event TEXT NOT NULL,
    state TEXT NOT NULL,
    native_ids TEXT NOT NULL DEFAULT '[]',
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    UNIQUE(store_id, request_id)
);
CREATE TABLE IF NOT EXISTS sources (
    store_id TEXT NOT NULL,
    native_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    PRIMARY KEY(store_id, native_id)
);
CREATE TABLE IF NOT EXISTS observations (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS observation_store_sequence ON observations(store_id, seq);
"""


class SUTJournal:
    """SQLite WAL journal storing native SUT store receipts, provenance, and observations."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "journal.sqlite3"
        with self.connection() as db:
            db.executescript(_JOURNAL_SCHEMA)
            version = int(db.execute("PRAGMA user_version").fetchone()[0])
            if version < _JOURNAL_SCHEMA_VERSION:
                db.execute(f"PRAGMA user_version={_JOURNAL_SCHEMA_VERSION}")

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_SECONDS)
        try:
            db.row_factory = sqlite3.Row
            db.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            with db:
                yield db
        finally:
            db.close()

    def store(self, store_id: str) -> dict[str, Any]:
        with self.connection() as db:
            row = db.execute("SELECT * FROM stores WHERE id=?", (store_id,)).fetchone()
        if row is None:
            raise KeyError("unknown SUT store")
        return dict(row)

    def create(self, store_id: str, scope: Mapping[str, Any], identity: Mapping[str, Any]) -> None:
        encoded = json.dumps(scope, sort_keys=True)
        spec = json.dumps(identity, sort_keys=True)
        with self.connection() as db:
            row = db.execute(
                "SELECT scope, identity FROM stores WHERE id=?", (store_id,)
            ).fetchone()
            if row is not None and (row["scope"], row["identity"]) != (encoded, spec):
                raise ValueError("store scope or native identity differs")
            db.execute(
                "INSERT OR IGNORE INTO stores(id, scope, identity) VALUES(?, ?, ?)",
                (store_id, encoded, spec),
            )

    def state(self, store_id: str, state: str, *, close: bool = False) -> None:
        with self.connection() as db:
            db.execute(
                "UPDATE stores SET state=?, closed=MAX(closed, ?) WHERE id=?",
                (state, int(close), store_id),
            )

    def receipts(self, store_id: str) -> list[dict[str, Any]]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM receipts WHERE store_id=? ORDER BY seq", (store_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def receipt(self, store_id: str, request_id: str) -> dict[str, Any] | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM receipts WHERE store_id=? AND request_id=?",
                (store_id, request_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def begin(
        self,
        store_id: str,
        request_id: str,
        fingerprint: str,
        event: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM receipts WHERE store_id=? AND request_id=?",
                (store_id, request_id),
            ).fetchone()
            if row is not None:
                if row["fingerprint"] != fingerprint:
                    raise ValueError("Add request_id was reused with different input")
                return dict(row)
            db.execute(
                "INSERT INTO receipts(store_id, request_id, fingerprint, event, state) "
                "VALUES(?, ?, ?, ?, ?)",
                (store_id, request_id, fingerprint, json.dumps(event), "running"),
            )
        return None

    def finish(
        self,
        store_id: str,
        request_id: str,
        state: str,
        *,
        native_ids: Sequence[str],
        event: Mapping[str, Any],
    ) -> None:
        with self.connection() as db:
            db.execute(
                "UPDATE receipts SET state=?, native_ids=? WHERE store_id=? AND request_id=?",
                (state, json.dumps(list(native_ids)), store_id, request_id),
            )
            for native_id in native_ids:
                db.execute(
                    "INSERT INTO sources VALUES(?, ?, ?, ?)",
                    (store_id, native_id, event["event_id"], event["session_id"]),
                )

    def sources(self, store_id: str) -> dict[str, tuple[str, str]]:
        with self.connection() as db:
            rows = db.execute("SELECT * FROM sources WHERE store_id=?", (store_id,)).fetchall()
        return {row["native_id"]: (row["event_id"], row["session_id"]) for row in rows}

    def observe(self, store_id: str, body: Mapping[str, Any]) -> int:
        with self.connection() as db:
            cursor = db.execute(
                "INSERT INTO observations(store_id, body) VALUES(?, ?)",
                (store_id, json.dumps(body)),
            )
            return int(cursor.lastrowid or 0)

    def observations(self, store_id: str, after: int, limit: int) -> list[dict[str, Any]]:
        if after < 0 or not 1 <= limit <= 10_000:
            raise ValueError("invalid observation page")
        with self.connection() as db:
            rows = db.execute(
                "SELECT seq, body FROM observations WHERE store_id=? AND seq>? "
                "ORDER BY seq LIMIT ?",
                (store_id, after, limit),
            ).fetchall()
        return [{**json.loads(row["body"]), "sequence": row["seq"]} for row in rows]

    def watermark(self, store_id: str) -> int:
        with self.connection() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM observations WHERE store_id=?", (store_id,)
            ).fetchone()
        return int(row[0])

    def delete(self, store_id: str) -> None:
        with self.connection() as db:
            db.execute("DELETE FROM sources WHERE store_id=?", (store_id,))
            db.execute("DELETE FROM receipts WHERE store_id=?", (store_id,))
            db.execute("UPDATE stores SET state='deleted', closed=1 WHERE id=?", (store_id,))


__all__ = ["SUTJournal"]
