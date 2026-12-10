"""Integration tests for TurnCheckpointStore and SUTJournal."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from mem_eval.common.contracts.governance import (
    TurnCheckpointKey,
    TurnCheckpointStatus,
)
from mem_eval.storage.run_store import RunStore
from mem_eval.storage.sut_journal import SUTJournal
from mem_eval.storage.turn_checkpoints import (
    TurnCheckpointError,
    TurnCheckpointStore,
)

_NOW = datetime(2026, 11, 12, tzinfo=UTC)


def _checkpoint_key(turn_id: str = "turn-1") -> TurnCheckpointKey:
    return TurnCheckpointKey(
        turn_id=turn_id,
        method_fingerprint="a" * 64,
        memory_store_id="store-1",
        stage_input_hash="b" * 64,
    )


def test_only_completed_checkpoint_is_resumable(tmp_path: Path) -> None:
    run_store = RunStore(tmp_path / "run.sqlite3")
    run_store.register_run("run-1", "a" * 64, "deploy", "1", now=_NOW)
    store = TurnCheckpointStore(run_store)
    key = _checkpoint_key()

    pending = store.begin(
        "run-1", key, session_id="session-1", affected_query_ids=("q1",), now=_NOW
    )
    assert pending.status == TurnCheckpointStatus.PENDING
    assert not store.is_completed("run-1", key)

    completed = store.complete("run-1", key, now=_NOW)
    assert completed.status == TurnCheckpointStatus.COMPLETED
    assert store.is_completed("run-1", key)
    assert completed.affected_query_ids == ("q1",)

    replayed = store.begin(
        "run-1", key, session_id="session-1", affected_query_ids=("q1",), now=_NOW
    )
    assert replayed.status == TurnCheckpointStatus.COMPLETED


def test_failed_checkpoint_blocks_completion_and_requires_begin(tmp_path: Path) -> None:
    run_store = RunStore(tmp_path / "run.sqlite3")
    run_store.register_run("run-1", "a" * 64, "deploy", "1", now=_NOW)
    store = TurnCheckpointStore(run_store)
    key = _checkpoint_key()
    store.begin("run-1", key, now=_NOW)
    failed = store.fail("run-1", key, error_class="ContentPolicyRejected", blocked=True, now=_NOW)
    assert failed.status == TurnCheckpointStatus.BLOCKED
    assert not store.is_completed("run-1", key)
    with pytest.raises(TurnCheckpointError):
        store.complete("run-1", key, now=_NOW)
    with pytest.raises(TurnCheckpointError):
        store.complete("run-1", _checkpoint_key("missing"), now=_NOW)


def test_same_turn_key_is_isolated_by_run(tmp_path: Path) -> None:
    run_store = RunStore(tmp_path / "run.sqlite3")
    run_store.register_run("run-1", "a" * 64, "deploy", "1", now=_NOW)
    run_store.register_run("run-2", "a" * 64, "deploy", "1", now=_NOW)
    store = TurnCheckpointStore(run_store)
    key = _checkpoint_key()
    store.begin("run-1", key, now=_NOW)
    store.begin("run-2", key, now=_NOW)
    store.complete("run-1", key, now=_NOW)
    assert store.is_completed("run-1", key)
    assert not store.is_completed("run-2", key)


def test_sut_journal_receipts_sources_and_observations(tmp_path: Path) -> None:
    journal = SUTJournal(tmp_path / "journal")
    journal.create("store-1", {"org": "eval"}, {"kind": "resurface"})
    assert journal.begin("store-1", "req-1", "fp-1", {"event_id": "e1"}) is None
    assert journal.begin("store-1", "req-1", "fp-1", {"event_id": "e1"}) is not None
    with pytest.raises(ValueError, match="different input"):
        journal.begin("store-1", "req-1", "fp-other", {"event_id": "e1"})
    journal.finish(
        "store-1",
        "req-1",
        "completed",
        native_ids=["n1"],
        event={"event_id": "e1", "session_id": "s1"},
    )
    assert journal.sources("store-1") == {"n1": ("e1", "s1")}
    seq = journal.observe("store-1", {"work_kind": "add"})
    assert journal.watermark("store-1") == seq
    assert journal.observations("store-1", 0, 10)[0]["work_kind"] == "add"
    journal.delete("store-1")
    assert journal.store("store-1")["state"] == "deleted"
