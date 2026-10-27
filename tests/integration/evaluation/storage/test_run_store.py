import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from template.evaluation.contracts.events import Event, EventActor, EventContext
from template.evaluation.contracts.specs import (
    ArtifactRef,
    StageResult,
    StageState,
    StageStatus,
)
from template.evaluation.storage.run_store import (
    LeaseConflict,
    LeaseValidationError,
    RunStore,
)

NOW = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)
HASH = "e" * 64


def stage(event_id: str = "event-1", execution: str = "exec-1"):
    result = StageResult(
        status=StageStatus.SUCCEEDED,
        artifacts=(ArtifactRef("stages/result.json", HASH, 12, "application/json"),),
        metrics={"duration_seconds": 0.5},
    )
    state = StageState(
        stage_execution_id=execution,
        run_id="run-1",
        sample_id=0,
        sample_attempt=1,
        stage_name="extract",
        input_sha256=HASH,
        status=StageStatus.SUCCEEDED,
        updated_at=NOW.isoformat(),
        result=result,
    )
    event = Event(
        schema_version=1,
        event_id=event_id,
        event_type="stage.completed",
        actor=EventActor.BUSINESS,
        occurred_at=NOW.isoformat(),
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


class RunStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "run.sqlite3"
        self.store = RunStore(self.path)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_event_artifact_and_state_are_committed_then_reopen(self) -> None:
        event, state = stage()
        lease = self.store.acquire_lease("exec-1", "worker-1", 30, now=NOW)
        self.store.commit_stage(event, state, lease, now=NOW)

        reopened = RunStore(self.path)
        self.assertEqual(reopened.get_stage_state("exec-1"), state)
        recovered_event = reopened.get_event("event-1")
        self.assertEqual(recovered_event.event_id, event.event_id)
        self.assertEqual(recovered_event.context, event.context)

    def test_read_only_store_rejects_writes(self) -> None:
        read_only = RunStore(self.path, read_only=True)
        with self.assertRaises(sqlite3.OperationalError):
            read_only.add_memory_store_reference(
                "store-1", "run-1", "readonly-reuse"
            )

    def test_active_lease_cannot_be_stolen(self) -> None:
        self.store.acquire_lease("exec-1", "worker-1", 30, now=NOW)
        with self.assertRaises(LeaseConflict):
            self.store.acquire_lease("exec-1", "worker-2", 30, now=NOW)

    def test_expired_lease_epoch_fences_old_owner(self) -> None:
        old = self.store.acquire_lease("exec-1", "worker-1", 1, now=NOW)
        new = self.store.acquire_lease(
            "exec-1", "worker-2", 30, now=NOW + timedelta(seconds=2)
        )
        self.assertEqual(new.epoch, old.epoch + 1)
        event, state = stage()
        with self.assertRaises(LeaseValidationError):
            self.store.commit_stage(
                event, state, old, now=NOW + timedelta(seconds=3)
            )

    def test_duplicate_event_rolls_back_state_and_metadata(self) -> None:
        event, state = stage()
        lease = self.store.acquire_lease("exec-1", "worker-1", 30, now=NOW)
        self.store.commit_stage(event, state, lease, now=NOW)

        duplicate_event, second_state = stage(event_id="event-1", execution="exec-2")
        second_lease = self.store.acquire_lease("exec-2", "worker-2", 30, now=NOW)
        with self.assertRaises(Exception):
            self.store.commit_stage(
                duplicate_event, second_state, second_lease, now=NOW
            )
        self.assertIsNone(self.store.get_stage_state("exec-2"))

    def test_event_context_mismatch_is_rejected_before_commit(self) -> None:
        event, state = stage()
        mismatched = replace(event, context=replace(event.context, run_id="other-run"))
        lease = self.store.acquire_lease("exec-1", "worker-1", 30, now=NOW)
        with self.assertRaises(Exception):
            self.store.commit_stage(mismatched, state, lease, now=NOW)
        self.assertIsNone(self.store.get_stage_state("exec-1"))


    def test_worker_connections_use_wal_and_30_second_busy_timeout(self) -> None:
        with self.store._connect() as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0],
                "wal",
            )
            self.assertEqual(
                connection.execute("PRAGMA busy_timeout").fetchone()[0],
                30_000,
            )


if __name__ == "__main__":
    unittest.main()
