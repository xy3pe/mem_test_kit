"""Integration tests for EvaluationJobStore dependency DAG and lease fencing."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mem_eval.benchmark.selection import select_query_first
from mem_eval.common.contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from mem_eval.storage.evaluation_jobs import EvaluationJobError, EvaluationJobStore
from mem_eval.storage.run_store import RunStore

_NOW = datetime(2026, 11, 12, tzinfo=UTC)


def _selected_bundle() -> SelectedBenchmarkBundle:
    profile = ContextProfile("full", "full", None)
    history = HistoryCase(
        history_id="h1",
        dataset_id="fixture",
        source_version="v1",
        context_profile_id="full",
        scope_org="fixture",
        scope_user="h1",
        events=(
            HistoryEvent(
                event_id="e1",
                turn_id="1",
                session_id="s1",
                role="user",
                content="memory",
            ),
        ),
    )
    queries = tuple(
        QueryCase(
            query_id=query_id,
            history_id="h1",
            question=query_id,
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="4",
        )
        for query_id in ("q1", "q2")
    )
    return select_query_first(
        (history,),
        queries,
        {"single_fact_recall": 2},
        source_id="fixture",
        source_version="v1",
        mapping_version="map-v1",
        context_profile=profile,
        selection_key="campaign-1",
    )


def _make_stores(tmp_path: Path) -> tuple[RunStore, EvaluationJobStore]:
    run_store = RunStore(tmp_path / "run.sqlite3")
    run_store.register_run("run-1", "a" * 64, "deploy", "1", now=_NOW)
    jobs = EvaluationJobStore(run_store)
    jobs.enqueue_bundle("run-1", _selected_bundle(), now=_NOW)
    return run_store, jobs


def test_query_jobs_wait_for_history_and_duplicate_enqueue_is_idempotent(tmp_path: Path) -> None:
    _, jobs = _make_stores(tmp_path)
    assert jobs.enqueue_bundle("run-1", _selected_bundle(), now=_NOW) == 0
    assert jobs.snapshot("run-1").queued == 3
    history = jobs.claim("run-1", "worker-1", 30, now=_NOW)
    assert history is not None
    assert history.kind == "history_build"
    assert jobs.claim("run-1", "worker-1", 30, now=_NOW) is None
    jobs.finish(history, "succeeded", now=_NOW)
    query = jobs.claim("run-1", "worker-1", 30, now=_NOW)
    assert query is not None
    assert query.kind == "query_eval"


def test_failed_history_blocks_queries_and_requeue_reopens(tmp_path: Path) -> None:
    _, jobs = _make_stores(tmp_path)
    history = jobs.claim("run-1", "worker-1", 30, now=_NOW)
    assert history is not None
    jobs.finish(history, "failed", now=_NOW)
    statuses = [job.status for job in jobs.list_jobs("run-1") if job.kind == "query_eval"]
    assert statuses == ["blocked", "blocked"]

    assert jobs.requeue_failed_history("run-1", "h1", now=_NOW) == 3
    assert [job.status for job in jobs.list_jobs("run-1")] == ["queued", "queued", "queued"]
    retried = jobs.claim("run-1", "worker-2", 30, now=_NOW)
    assert retried is not None
    assert retried.kind == "history_build"


def test_claim_serializes_queries_for_same_history(tmp_path: Path) -> None:
    _, jobs = _make_stores(tmp_path)
    history = jobs.claim("run-1", "worker-1", 30, now=_NOW)
    assert history is not None
    jobs.finish(history, "succeeded", now=_NOW)
    first = jobs.claim("run-1", "worker-1", 30, now=_NOW)
    assert first is not None
    assert first.query_id == "q1"
    assert jobs.claim("run-1", "worker-2", 30, now=_NOW) is None


def test_query_retry_requires_failed_run_and_records_event(tmp_path: Path) -> None:
    run_store, jobs = _make_stores(tmp_path)
    history = jobs.claim("run-1", "worker", 30, now=_NOW)
    assert history is not None
    jobs.finish(history, "succeeded", now=_NOW)
    first = jobs.claim("run-1", "worker", 30, now=_NOW)
    assert first is not None
    failed = jobs.finish(first, "failed", now=_NOW)
    second = jobs.claim("run-1", "worker", 30, now=_NOW)
    assert second is not None
    blocked = jobs.finish(second, "blocked", now=_NOW)

    with pytest.raises(EvaluationJobError):
        jobs.requeue_failed_query(failed, "rate_limited", now=_NOW)
    run_store.set_run_status("run-1", "failed", now=_NOW)
    with pytest.raises(EvaluationJobError):
        jobs.requeue_failed_query(blocked, "rate_limited", now=_NOW)
    jobs.requeue_failed_query(failed, "rate_limited", now=_NOW)
    with pytest.raises(EvaluationJobError):
        jobs.requeue_failed_query(failed, "rate_limited", now=_NOW)

    status = {job.query_id: job.status for job in jobs.list_jobs("run-1")}
    assert status == {"": "succeeded", failed.query_id: "queued", blocked.query_id: "blocked"}
    with sqlite3.connect(run_store.database_path) as db:
        events = db.execute("SELECT event_type FROM events WHERE run_id='run-1'").fetchall()
    assert events == [("canonical.query.requeued",)]


def test_claim_prioritizes_larger_history_backlog_and_preserves_query_order(tmp_path: Path) -> None:
    _, jobs = _make_stores(tmp_path)
    with sqlite3.connect(jobs.database_path) as db:
        db.execute("""INSERT INTO evaluation_jobs
            (job_id,run_id,kind,history_id,query_id,status,payload_sha256,created_at,updated_at)
            SELECT 'b'||job_id,run_id,kind,'h2',query_id,status,payload_sha256,created_at,updated_at
            FROM evaluation_jobs WHERE history_id='h1'""")
        db.execute("""INSERT INTO evaluation_jobs
            (job_id,run_id,kind,history_id,query_id,status,payload_sha256,created_at,updated_at)
            VALUES ('extra','run-1','query_eval','h2','q3','queued','a','','')""")
        db.commit()
    history = jobs.claim("run-1", "w1", 30, now=_NOW)
    assert history and history.history_id == "h2"
    jobs.finish(history, "succeeded", now=_NOW)
    query = jobs.claim("run-1", "w1", 30, now=_NOW)
    assert query and query.query_id == "q1" and query.history_id == "h2"
    other = jobs.claim("run-1", "w2", 30, now=_NOW)
    assert other and other.kind == "history_build" and other.history_id == "h1"
