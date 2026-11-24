import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from template.evaluation.contracts.governance import (
    TurnCheckpointKey,
    TurnCheckpointStatus,
)
from template.evaluation.storage.run_store import RunStore
from template.evaluation.storage.turn_checkpoints import (
    TurnCheckpointError,
    TurnCheckpointStore,
)
from template.evaluation.control.turn_checkpointing import (
    execute_checkpointed_turn,
)


NOW = datetime(2026, 11, 12, tzinfo=timezone.utc)


def checkpoint_key(turn_id: str = "turn-1") -> TurnCheckpointKey:
    return TurnCheckpointKey(
        turn_id=turn_id,
        method_fingerprint="a" * 64,
        memory_store_id="store-1",
        stage_input_hash="b" * 64,
    )


class TurnCheckpointTests(unittest.TestCase):
    def test_only_completed_checkpoint_is_resumable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_store = RunStore(Path(directory) / "run.sqlite3")
            run_store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            store = TurnCheckpointStore(run_store)
            key = checkpoint_key()

            pending = store.begin(
                "run-1",
                key,
                session_id="session-1",
                affected_query_ids=("q1",),
                now=NOW,
            )
            self.assertEqual(pending.status, TurnCheckpointStatus.PENDING)
            self.assertFalse(store.is_completed("run-1", key))

            completed = store.complete("run-1", key, now=NOW)
            self.assertEqual(completed.status, TurnCheckpointStatus.COMPLETED)
            self.assertTrue(store.is_completed("run-1", key))
            self.assertEqual(completed.affected_query_ids, ("q1",))

            replayed = store.begin(
                "run-1",
                key,
                session_id="session-1",
                affected_query_ids=("q1",),
                now=NOW,
            )
            self.assertEqual(replayed.status, TurnCheckpointStatus.COMPLETED)

    def test_failed_checkpoint_does_not_count_as_completed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_store = RunStore(Path(directory) / "run.sqlite3")
            run_store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            store = TurnCheckpointStore(run_store)
            key = checkpoint_key()
            store.begin("run-1", key, now=NOW)
            failed = store.fail(
                "run-1",
                key,
                error_class="ContentPolicyRejected",
                blocked=True,
                now=NOW,
            )

            self.assertEqual(failed.status, TurnCheckpointStatus.BLOCKED)
            self.assertFalse(store.is_completed("run-1", key))
            with self.assertRaises(TurnCheckpointError):
                store.complete("run-1", key, now=NOW)

    def test_execute_checkpointed_turn_skips_completed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_store = RunStore(Path(directory) / "run.sqlite3")
            run_store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            store = TurnCheckpointStore(run_store)
            calls = []

            def execute():
                calls.append("called")
                return len(calls)

            first = execute_checkpointed_turn(
                store,
                run_id="run-1",
                key=checkpoint_key("turn-execute"),
                session_id="session-1",
                affected_query_ids=("q1",),
                execute=execute,
            )
            second = execute_checkpointed_turn(
                store,
                run_id="run-1",
                key=checkpoint_key("turn-execute"),
                session_id="session-1",
                affected_query_ids=("q1",),
                execute=execute,
            )

            self.assertFalse(first.skipped)
            self.assertEqual(first.value, 1)
            self.assertTrue(second.skipped)
            self.assertEqual(calls, ["called"])

    def test_complete_requires_begin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_store = RunStore(Path(directory) / "run.sqlite3")
            run_store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            store = TurnCheckpointStore(run_store)
            with self.assertRaises(TurnCheckpointError):
                store.complete("run-1", checkpoint_key("missing"), now=NOW)


    def test_same_turn_key_is_isolated_by_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_store = RunStore(Path(directory) / "run.sqlite3")
            run_store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            run_store.register_run("run-2", "a" * 64, "deploy", "1", now=NOW)
            store = TurnCheckpointStore(run_store)
            key = checkpoint_key()

            first = store.begin("run-1", key, now=NOW)
            second = store.begin("run-2", key, now=NOW)

            self.assertEqual(first.status, TurnCheckpointStatus.PENDING)
            self.assertEqual(second.status, TurnCheckpointStatus.PENDING)
            self.assertFalse(store.is_completed("run-1", key))
            self.assertFalse(store.is_completed("run-2", key))

if __name__ == "__main__":
    unittest.main()
