"""Integration tests for HistoryQueryScheduler and HistoryQueryWorkerPool."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from mem_eval.benchmark.selection import select_query_first
from mem_eval.common.contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from mem_eval.engine.history_query_scheduler import (
    HistoryQueryPoolConfig,
    HistoryQueryScheduler,
    HistoryQueryWorkerOutcome,
    HistoryQueryWorkerPool,
)
from mem_eval.storage.evaluation_jobs import EvaluationJob, EvaluationJobStore
from mem_eval.storage.run_store import RunStore

NOW = datetime(2026, 11, 12, tzinfo=UTC)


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


class HistoryQuerySchedulerTests(unittest.TestCase):
    """Verify DAG execution order from history_build through dependent query_eval jobs."""

    def test_worker_builds_one_history_then_runs_queries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory) / "run.sqlite3")
            store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            scheduler = HistoryQueryScheduler("run-1", EvaluationJobStore(store))
            self.assertEqual(scheduler.enqueue_bundle(_selected_bundle(), now=NOW), 3)
            seen: list[str] = []

            def execute(job: EvaluationJob) -> HistoryQueryWorkerOutcome:
                seen.append(job.kind)
                return HistoryQueryWorkerOutcome("succeeded")

            result = HistoryQueryWorkerPool(
                scheduler,
                execute,
                HistoryQueryPoolConfig(workers=1, lease_seconds=30, poll_seconds=0.01),
            ).run()
            self.assertEqual(seen, ["history_build", "query_eval", "query_eval"])
            self.assertEqual(result.succeeded, 3)
            self.assertTrue(scheduler.status().terminal)


def test_idle_workers_share_one_poll_and_wake_when_history_finishes(tmp_path: Path) -> None:
    import time
    from unittest.mock import patch

    store = RunStore(tmp_path / "run.sqlite3")
    store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
    scheduler = HistoryQueryScheduler("run-1", EvaluationJobStore(store))
    scheduler.enqueue_bundle(_selected_bundle(), now=NOW)

    def execute(job: EvaluationJob) -> str:
        time.sleep(0.08)
        return "succeeded"

    with patch.object(scheduler, "claim", wraps=scheduler.claim) as claim:
        result = HistoryQueryWorkerPool(
            scheduler,
            execute,
            HistoryQueryPoolConfig(workers=12, lease_seconds=30, poll_seconds=0.02),
        ).run()
    assert result.succeeded == 3
    assert claim.call_count < 35, "idle workers must coalesce their SQLite polls"


def test_claim_error_reaches_pool_caller(tmp_path: Path) -> None:
    from unittest.mock import patch

    import pytest

    store = RunStore(tmp_path / "run.sqlite3")
    scheduler = HistoryQueryScheduler("run-1", EvaluationJobStore(store))
    pool = HistoryQueryWorkerPool(
        scheduler, lambda job: "succeeded", HistoryQueryPoolConfig(workers=2, lease_seconds=30)
    )
    with (
        patch.object(scheduler, "claim", side_effect=OSError("disk failure")),
        pytest.raises(OSError, match="disk failure"),
    ):
        pool.run()


if __name__ == "__main__":
    unittest.main()
