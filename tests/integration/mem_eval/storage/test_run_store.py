"""Integration tests for RunStore WAL schema, leases, stage commits, replay, and scheduler."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mem_eval.common.contracts.events import Event, EventActor, EventContext
from mem_eval.common.contracts.specs import (
    ArtifactRef,
    StageResult,
    StageState,
    StageStatus,
)
from mem_eval.storage.run_store import (
    SCHEMA_VERSION,
    LeaseConflict,
    LeaseValidationError,
    RunStore,
    SchedulerQueueFull,
)

_NOW = datetime(2026, 10, 23, 0, 0, tzinfo=UTC)
_HASH = "e" * 64


def _make_stage(event_id: str = "event-1", execution: str = "exec-1") -> tuple[Event, StageState]:
    result = StageResult(
        status=StageStatus.SUCCEEDED,
        artifacts=(ArtifactRef("stages/result.json", _HASH, 12, "application/json"),),
        metrics={"duration_seconds": 0.5},
    )
    state = StageState(
        stage_execution_id=execution,
        run_id="run-1",
        sample_id=0,
        sample_attempt=1,
        stage_name="extract",
        input_sha256=_HASH,
        status=StageStatus.SUCCEEDED,
        updated_at=_NOW.isoformat(),
        result=result,
    )
    event = Event(
        schema_version=1,
        event_id=event_id,
        event_type="stage.completed",
        actor=EventActor.BUSINESS,
        occurred_at=_NOW.isoformat(),
        context=EventContext(
            run_id="run-1",
            sample_id=0,
            sample_attempt=1,
            stage_execution_id=execution,
            stage_name="extract",
        ),
        payload={"stage_state": state},
    )
    return event, state


def test_event_artifact_and_state_are_committed_then_reopen(tmp_path: Path) -> None:
    path = tmp_path / "run.sqlite3"
    store = RunStore(path)
    event, state = _make_stage()
    lease = store.acquire_lease("exec-1", "worker-1", 30, now=_NOW)
    store.commit_stage(event, state, lease, now=_NOW)

    reopened = RunStore(path)
    assert reopened.get_stage_state("exec-1") == state
    recovered_event = reopened.get_event("event-1")
    assert recovered_event is not None
    assert recovered_event.event_id == event.event_id
    assert recovered_event.context == event.context
    assert reopened.replay_stage_projection("run-1") == 1


def test_read_only_store_rejects_writes(tmp_path: Path) -> None:
    path = tmp_path / "run.sqlite3"
    RunStore(path)
    read_only = RunStore(path, read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        read_only.add_memory_store_reference("store-1", "run-1", "readonly-reuse")


def test_active_lease_cannot_be_stolen_and_epoch_fences_old_owner(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run.sqlite3")
    old = store.acquire_lease("exec-1", "worker-1", 1, now=_NOW)
    with pytest.raises(LeaseConflict):
        store.acquire_lease("exec-1", "worker-2", 30, now=_NOW)
    new = store.acquire_lease("exec-1", "worker-2", 30, now=_NOW + timedelta(seconds=2))
    assert new.epoch == old.epoch + 1
    event, state = _make_stage()
    with pytest.raises(LeaseValidationError):
        store.commit_stage(event, state, old, now=_NOW + timedelta(seconds=3))


def test_duplicate_event_and_context_mismatch_roll_back(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run.sqlite3")
    event, state = _make_stage()
    lease = store.acquire_lease("exec-1", "worker-1", 30, now=_NOW)
    store.commit_stage(event, state, lease, now=_NOW)

    dup_event, second_state = _make_stage(event_id="event-1", execution="exec-2")
    second_lease = store.acquire_lease("exec-2", "worker-2", 30, now=_NOW)
    with pytest.raises(sqlite3.IntegrityError):
        store.commit_stage(dup_event, second_state, second_lease, now=_NOW)
    assert store.get_stage_state("exec-2") is None

    mismatched = replace(event, event_id="event-2", context=replace(event.context, run_id="other"))
    third_lease = store.acquire_lease("exec-3", "worker-3", 30, now=_NOW)
    _, third_state = _make_stage(event_id="event-2", execution="exec-3")
    with pytest.raises(RuntimeError):
        store.commit_stage(mismatched, third_state, third_lease, now=_NOW)
    assert store.get_stage_state("exec-3") is None


def test_wal_busy_timeout_and_user_version_pragmas(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run.sqlite3")
    with store._connect() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_scheduler_lifecycle_queue_limit_and_retry(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run.sqlite3")
    store.register_run("run-1", "a" * 64, "deploy", "1", now=_NOW)
    store.configure_schedule(
        "run-1", max_workers=1, queue_limit=2, priority=5, max_attempts=2, now=_NOW
    )
    assert store.enqueue_scheduler_jobs("run-1", (0, 1), payload_sha256=_HASH, now=_NOW) == 2
    with pytest.raises(SchedulerQueueFull):
        store.enqueue_scheduler_jobs("run-1", (2,), payload_sha256=_HASH, now=_NOW)

    job = store.claim_scheduler_job("run-1", "w1", 30, now=_NOW)
    assert job is not None
    assert store.claim_scheduler_job("run-1", "w2", 30, now=_NOW) is None
    finished, retry_id = store.finish_scheduler_job(
        job, "failed", failure_class="timeout", now=_NOW
    )
    assert finished.status == "failed"
    assert retry_id is not None
    assert store.scheduler_snapshot("run-1").queued == 2
