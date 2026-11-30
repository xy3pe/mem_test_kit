import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from template.evaluation.benchmark.selection import select_query_first
from template.evaluation.contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    TaskFamily,
)
from template.evaluation.storage.evaluation_jobs import EvaluationJobError, EvaluationJobStore
from template.evaluation.storage.run_store import RunStore


NOW = datetime(2026, 11, 12, tzinfo=timezone.utc)


def selected_bundle():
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


class EvaluationJobStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.run_store = RunStore(Path(self.temporary.name) / "run.sqlite3")
        self.run_store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
        self.jobs = EvaluationJobStore(self.run_store)
        self.jobs.enqueue_bundle("run-1", selected_bundle(), now=NOW)

    def tearDown(self):
        self.temporary.cleanup()

    def test_query_jobs_wait_for_history_and_duplicate_enqueue_is_idempotent(self):
        self.assertEqual(self.jobs.enqueue_bundle("run-1", selected_bundle(), now=NOW), 0)
        self.assertEqual(self.jobs.snapshot("run-1").queued, 3)
        history = self.jobs.claim("run-1", "worker-1", 30, now=NOW)
        self.assertEqual(history.kind, "history_build")
        self.assertIsNone(self.jobs.claim("run-1", "worker-1", 30, now=NOW))
        self.jobs.finish(history, "succeeded", now=NOW)
        query = self.jobs.claim("run-1", "worker-1", 30, now=NOW)
        self.assertEqual(query.kind, "query_eval")

    def test_failed_history_blocks_queries(self):
        history = self.jobs.claim("run-1", "worker-1", 30, now=NOW)
        self.jobs.finish(history, "failed", now=NOW)
        statuses = [job.status for job in self.jobs.list_jobs("run-1") if job.kind == "query_eval"]
        self.assertEqual(statuses, ["blocked", "blocked"])

    def test_claim_serializes_queries_for_same_history(self):
        history = self.jobs.claim("run-1", "worker-1", 30, now=NOW)
        self.jobs.finish(history, "succeeded", now=NOW)
        first = self.jobs.claim("run-1", "worker-1", 30, now=NOW)
        self.assertEqual(first.query_id, "q1")
        self.assertIsNone(self.jobs.claim("run-1", "worker-2", 30, now=NOW))

    def test_requeue_failed_history_reopens_blocked_queries(self):
        history = self.jobs.claim("run-1", "worker-1", 30, now=NOW)
        self.jobs.finish(history, "failed", now=NOW)
        self.assertEqual(
            self.jobs.requeue_failed_history("run-1", "h1", now=NOW),
            3,
        )
        self.assertEqual(
            [job.status for job in self.jobs.list_jobs("run-1")],
            ["queued", "queued", "queued"],
        )
        retried = self.jobs.claim("run-1", "worker-2", 30, now=NOW)
        self.assertEqual(retried.kind, "history_build")

    def test_query_retry_requires_failed_run_and_preserves_history_and_blocked_query(self):
        history = self.jobs.claim("run-1", "worker", 30, now=NOW)
        self.jobs.finish(history, "succeeded", now=NOW)
        first = self.jobs.claim("run-1", "worker", 30, now=NOW)
        failed = self.jobs.finish(first, "failed", now=NOW)
        second = self.jobs.claim("run-1", "worker", 30, now=NOW)
        blocked = self.jobs.finish(second, "blocked", now=NOW)
        with self.assertRaises(EvaluationJobError):
            self.jobs.requeue_failed_query(failed, "rate_limited", now=NOW)
        self.run_store.set_run_status("run-1", "failed", now=NOW)
        with self.assertRaises(EvaluationJobError):
            self.jobs.requeue_failed_query(blocked, "rate_limited", now=NOW)
        self.jobs.requeue_failed_query(failed, "rate_limited", now=NOW)
        with self.assertRaises(EvaluationJobError):
            self.jobs.requeue_failed_query(failed, "rate_limited", now=NOW)
        status = {job.query_id: job.status for job in self.jobs.list_jobs("run-1")}
        self.assertEqual(status, {"": "succeeded", failed.query_id: "queued",
                                  blocked.query_id: "blocked"})
        with sqlite3.connect(self.run_store.database_path) as db:
            events = db.execute(
                "SELECT event_type FROM events WHERE run_id='run-1'"
            ).fetchall()
        self.assertEqual(events, [("canonical.query.requeued",)])


if __name__ == "__main__":
    unittest.main()
