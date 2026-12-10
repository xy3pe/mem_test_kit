"""Append-only event log, atomic stage projection commits, artifacts, and replay."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.events import Event, EventActor, EventContext, serialize_event
from mem_eval.common.contracts.serialization import ContractError, canonical_json_bytes
from mem_eval.common.contracts.specs import ArtifactRef, Lease, StageResult, StageState, StageStatus
from mem_eval.storage.lease_repo import LeaseRepository
from mem_eval.storage.schema import (
    ProjectionConflict,
    RunStoreError,
    connect_sqlite,
    now_utc,
    write_transaction,
)

_TERMINAL_STAGE_EVENTS = frozenset(
    {"stage.completed", "stage.failed", "stage.blocked", "stage.infra_deferred"}
)


def _deserialize_stage_result(raw: bytes | None) -> StageResult | None:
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


def _deserialize_stage_state(payload: Mapping[str, Any]) -> StageState:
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


def _decode_event(raw: bytes | str) -> Event:
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    payload = json.loads(raw_bytes.decode("utf-8"))
    return Event(
        schema_version=payload["schema_version"],
        event_id=payload["event_id"],
        event_type=payload["event_type"],
        actor=EventActor(payload["actor"]),
        occurred_at=payload["occurred_at"],
        context=EventContext(**payload["context"]),
        payload=payload["payload"],
    )


def _event_matches_state(event: Event, state: StageState) -> bool:
    ctx = event.context
    return (
        ctx.run_id == state.run_id
        and ctx.sample_id == state.sample_id
        and ctx.sample_attempt == state.sample_attempt
        and ctx.stage_execution_id == state.stage_execution_id
        and ctx.stage_name == state.stage_name
    )


class EventRepository:
    """Repository for events, artifacts, stage_states, and projection replay."""

    def __init__(self, database_path: Path, *, read_only: bool = False) -> None:
        self.database_path = database_path
        self._read_only = read_only

    @staticmethod
    def make_control_event(
        event_type: str,
        run_id: str,
        occurred_at: str,
        payload: Mapping[str, object],
        **ctx_fields: Any,
    ) -> Event:
        return Event(
            schema_version=1,
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            actor=EventActor.CONTROL,
            occurred_at=occurred_at,
            context=EventContext(
                run_id=run_id,
                sample_id=ctx_fields.get("sample_id"),
                sample_attempt=ctx_fields.get("sample_attempt"),
                worker_id=ctx_fields.get("worker_id"),
            ),
            payload=payload,
        )

    @staticmethod
    def insert_event(connection: sqlite3.Connection, event: Event) -> None:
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

    def append_event(self, event: Event) -> None:
        if not isinstance(event, Event):
            raise RunStoreError("append_event requires Event")
        with write_transaction(self.database_path) as connection:
            self.insert_event(connection, event)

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
        if not _event_matches_state(event, state):
            raise RunStoreError("event context does not match stage state")
        if "stage_state" not in event.payload:
            raise RunStoreError("stage event payload must contain stage_state")
        current = now_utc(now)
        result_body = canonical_json_bytes(state.result) if state.result is not None else None
        with write_transaction(self.database_path) as connection:
            LeaseRepository.validate_stage_lease(connection, state, lease, current)
            self.insert_event(connection, event)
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
                    state.stage_execution_id,
                    state.run_id,
                    state.sample_id,
                    state.sample_attempt,
                    state.stage_name,
                    state.input_sha256,
                    state.status.value,
                    state.updated_at,
                    result_body,
                ),
            )
            LeaseRepository.release_lease(connection, lease.resource_id)

    def get_stage_state(self, stage_execution_id: str) -> StageState | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                "SELECT * FROM stage_states WHERE stage_execution_id = ?",
                (stage_execution_id,),
            ).fetchone()
        return None if row is None else _stage_from_row(row)

    def list_stage_states(self, run_id: str) -> tuple[StageState, ...]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            rows = connection.execute(
                "SELECT * FROM stage_states WHERE run_id = ? "
                "ORDER BY updated_at, stage_execution_id",
                (run_id,),
            ).fetchall()
        return tuple(_stage_from_row(row) for row in rows)

    def get_event(self, event_id: str) -> Event | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                "SELECT body FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return None if row is None else _decode_event(row["body"])

    def list_events(self, run_id: str, event_type: str | None = None) -> tuple[Event, ...]:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            if event_type is None:
                rows = connection.execute(
                    "SELECT body FROM events WHERE run_id = ? ORDER BY rowid", (run_id,)
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT body FROM events WHERE run_id = ? AND event_type = ? ORDER BY rowid",
                    (run_id, event_type),
                ).fetchall()
        return tuple(_decode_event(row["body"]) for row in rows)

    def get_artifact(self, path: str, sha256: str) -> ArtifactRef | None:
        with connect_sqlite(self.database_path, read_only=self._read_only) as connection:
            row = connection.execute(
                "SELECT * FROM artifacts WHERE path = ? AND sha256 = ?", (path, sha256)
            ).fetchone()
        if row is None:
            return None
        return ArtifactRef(
            path=row["path"],
            sha256=row["sha256"],
            size=row["size"],
            media_type=row["media_type"],
        )

    def replay_stage_projection(self, run_id: str) -> int:
        """Rebuild stage_states projection from append-only terminal stage events."""
        states: dict[str, StageState] = {}
        for event in self.list_events(run_id):
            if event.event_type not in _TERMINAL_STAGE_EVENTS:
                continue
            payload = event.payload.get("stage_state")
            if not isinstance(payload, Mapping):
                raise ProjectionConflict(
                    f"terminal Stage event lacks stage_state: {event.event_id}"
                )
            state = _deserialize_stage_state(payload)
            state_key = (
                state.run_id,
                state.stage_execution_id,
                state.stage_name,
                state.sample_attempt,
            )
            event_key = (
                event.context.run_id,
                event.context.stage_execution_id,
                event.context.stage_name,
                event.context.sample_attempt,
            )
            if state_key != event_key:
                raise ProjectionConflict(f"event and stage_state identity differ: {event.event_id}")
            previous = states.get(state.stage_execution_id)
            if (
                previous is not None
                and previous != state
                and previous.status == StageStatus.SUCCEEDED
            ):
                raise ProjectionConflict("succeeded Stage projection cannot be replaced by replay")
            states[state.stage_execution_id] = state

        with write_transaction(self.database_path) as connection:
            connection.execute("DELETE FROM stage_states WHERE run_id = ?", (run_id,))
            for state in states.values():
                result_body = (
                    canonical_json_bytes(state.result) if state.result is not None else None
                )
                connection.execute(
                    """
                    INSERT INTO stage_states(
                      stage_execution_id, run_id, sample_id, sample_attempt, stage_name,
                      input_sha256, status, updated_at, result_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        state.stage_execution_id,
                        state.run_id,
                        state.sample_id,
                        state.sample_attempt,
                        state.stage_name,
                        state.input_sha256,
                        state.status.value,
                        state.updated_at,
                        result_body,
                    ),
                )
        return len(states)


__all__ = ["EventRepository"]
