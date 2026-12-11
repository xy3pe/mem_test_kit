"""Integration tests for canonical launcher retries, failed-job cleanup, and Milvus release."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mem_eval.engine.history_query_scheduler import HistoryQueryWorkerOutcome
from mem_eval.engine.launcher import (
    CANONICAL_CUTOFFS,
    JobEnvironmentSpec,
    MilvusCollectionReleaser,
    QueryRetryRequest,
    build_job_environment,
    history_build_path,
    query_result_path,
    retry_failed_query,
)
from mem_eval.engine.workers.canonical_worker import cleanup_failed_history_job
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJob, EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from tests.integration.mem_eval.engine._launcher_helpers import (
    make_identity,
    make_launcher,
    make_selection,
)


class _FakeMilvusClient:
    """In-memory stub for ``MilvusCollectionReleaser`` release/close checks."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self.existing: set[str] = set()
        self.released: list[str] = []
        self.closed = False

    def has_collection(self, *, collection_name: str) -> bool:
        return collection_name in self.existing

    def release_collection(self, *, collection_name: str) -> None:
        self.released.append(collection_name)

    def close(self) -> None:
        self.closed = True


class CanonicalLauncherRecoveryTests(unittest.TestCase):
    """Verify claim-epoch attempts, single-query recovery, store cleanup, and Milvus release."""

    def test_retried_job_uses_claim_epoch_as_attempt(self) -> None:
        selections = {"source_a": make_selection("source_a")}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = make_launcher(
                experiment_root=root,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                selections=selections,
            )
            launcher.prepare()
            jobs = EvaluationJobStore(run_store)
            first = jobs.claim("run-1", "worker-1", 30)
            self.assertIsNotNone(first)
            if first is None:
                self.fail("expected initial history job")
            jobs.finish(first, "failed")
            jobs.requeue_failed_history("run-1", first.history_id)
            retried = jobs.claim("run-1", "worker-2", 30)
            self.assertIsNotNone(retried)
            if retried is None:
                self.fail("expected requeued history job")
            with (
                patch.dict(
                    os.environ,
                    {
                        "CANONICAL_MEMORY_CONFIG": "/tmp/memory.yml",
                        "CANONICAL_SUT_CONFIG": "/tmp/sut.yml",
                        "CANONICAL_EVALUATOR_CONFIG": "/tmp/evaluator.yml",
                    },
                ),
                patch(
                    "mem_eval.engine.launcher.launcher.subprocess.run",
                    return_value=Mock(returncode=0),
                ) as run,
            ):
                # pylint: disable=protected-access
                launcher._execute_job(retried)
            command = run.call_args.args[0]
            attempt_index = command.index("--attempt")
            self.assertEqual(retried.lease_epoch, 3)
            self.assertEqual(command[attempt_index + 1], "3")

    def test_retry_resumes_only_failed_query_and_republishes_report(self) -> None:
        bundle = make_selection("source_a")
        query = bundle.queries[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "runtime/run_store.sqlite3"
            store = RunStore(database)
            artifacts = ArtifactStore(root / "artifacts")
            launcher = make_launcher(
                experiment_root=root,
                run_store=store,
                artifact_store=artifacts,
                selections={"source_a": bundle},
            )
            launcher.prepare()
            history_job = launcher.job_store.claim("run-1", "test", 30)
            self.assertIsNotNone(history_job)
            if history_job is None:
                self.fail("expected history job")
            launcher.job_store.finish(history_job, "succeeded")
            artifacts.put_json(
                history_build_path(query.history_id),
                {"history_id": query.history_id, "source_id": "source_a"},
            )

            def fail_once(job: EvaluationJob) -> HistoryQueryWorkerOutcome:
                output = root / "canonical-worker/query_eval" / job.job_id
                output.mkdir(parents=True)
                (output / "outcome.json").write_text(
                    json.dumps({"status": "failed", "failure_class": "ModelCallError"}),
                    encoding="utf-8",
                )
                (output / "worker.log").write_text("first execution failed\n", encoding="utf-8")
                (output / "api_audit.jsonl").write_text(
                    json.dumps(
                        {
                            "event": "model_call_attempt",
                            "stage": "answer",
                            "query_id": query.query_id,
                            "status": "error",
                            "http_status": 429,
                            "failure_class": "rate_limited",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                return HistoryQueryWorkerOutcome("failed")

            with patch.object(launcher, "_execute_job", side_effect=fail_once):
                self.assertFalse(launcher.run().complete)

            retry_failed_query(
                QueryRetryRequest(
                    experiment_root=root,
                    artifact_root=artifacts.root,
                    run_store_path=database,
                    run_id="run-1",
                    query_id=query.query_id,
                    apply=True,
                )
            )
            resumed = make_launcher(
                experiment_root=root,
                run_store=store,
                artifact_store=artifacts,
                selections={"source_a": bundle},
            )

            def succeed(job: EvaluationJob) -> HistoryQueryWorkerOutcome:
                self.assertEqual((job.kind, job.query_id), ("query_eval", query.query_id))
                artifacts.put_json(
                    query_result_path(query.query_id),
                    {
                        "schema_version": 4,
                        "cutoffs": {
                            str(cutoff): {
                                "evaluation": {
                                    "query_id": query.query_id,
                                    "source_id": "source_a",
                                    "history_id": query.history_id,
                                    "canonical_family": query.canonical_family.value,
                                    "raw_family": query.raw_family,
                                    "protocol_id": "fixture-v1",
                                    "context_profile_id": "full",
                                    "feature_arm": "TS",
                                    "top_k": cutoff,
                                    "status": "succeeded",
                                    "retrieval_status": "succeeded",
                                    "qa_status": "succeeded",
                                    "usage_observed": True,
                                    "judge_passed": True,
                                    "primary_metric_name": "qa_accuracy",
                                    "primary_metric_value": 1.0,
                                }
                            }
                            for cutoff in CANONICAL_CUTOFFS
                        },
                    },
                )
                return HistoryQueryWorkerOutcome("succeeded")

            with patch.object(resumed, "_execute_job", side_effect=succeed) as execute:
                self.assertTrue(resumed.run().complete)
            execute.assert_called_once()
            self.assertTrue((root / "EXPERIMENT_COMPLETE").exists())
            self.assertFalse((root / "EXPERIMENT_FAILED").exists())
            self.assertEqual(len(list((root / "runtime/retry-history").glob("*/report.json"))), 1)
            run_record = store.get_run("run-1")
            self.assertIsNotNone(run_record)
            if run_record is None:
                self.fail("expected run record in RunStore")
            self.assertEqual(run_record.status, "completed")

    def test_failed_history_job_cleans_allocated_store(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = root / "history.json"
            history.write_text(json.dumps({"sample_id": 7}), encoding="utf-8")
            args = SimpleNamespace(
                kind="history_build",
                history_artifact=str(history),
                run_store=str(root / "runtime/run_store.sqlite3"),
                artifact_root=str(root / "artifacts"),
                run_id="run-1",
                attempt="1",
            )
            lifecycle = Mock()
            lifecycle.cleanup_failed_attempt.return_value = (
                {"memory_store_id": "store-1", "ok": True},
            )
            with patch(
                "mem_eval.engine.workers.canonical_worker.MemoryStoreLifecycle",
                return_value=lifecycle,
            ):
                result = cleanup_failed_history_job(
                    args,
                    outcome_status="failed",
                    failure_class="ModelCallError",
                )
            self.assertTrue(result["attempted"])
            self.assertEqual(result["results"], [{"memory_store_id": "store-1", "ok": True}])
            cleanup_request = lifecycle.cleanup_failed_attempt.call_args.args[0]
            self.assertEqual(cleanup_request.sample_id, 7)
            self.assertEqual(cleanup_request.sample_attempt, 1)
            self.assertEqual(cleanup_request.outcome_status, "failed")
            self.assertEqual(cleanup_request.failure_class, "ModelCallError")

    def test_settled_history_releases_milvus_collections_once_and_skips_reuse(self) -> None:
        clients: dict[str, _FakeMilvusClient] = {}

        def factory(uri: str) -> _FakeMilvusClient:
            client = _FakeMilvusClient(uri)
            clients[uri] = client
            return client

        bundle = make_selection("longmemeval")
        history = bundle.histories[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = make_identity(
                run_id="run-release-test",
                attempt_id="1",
                method_fingerprint="a" * 64,
                deployment_id="b" * 64,
            )
            launcher = make_launcher(
                experiment_root=root / "exp",
                run_store=RunStore(root / "run_store.sqlite3"),
                artifact_store=ArtifactStore(root / "artifacts"),
                selections={"longmemeval": bundle},
                identity=identity,
                job_worker_command=("true",),
                milvus_client_factory=factory,
            )
            launcher.prepare()
            self.assertIsNotNone(launcher.artifacts)
            if launcher.artifacts is None:
                self.fail("expected launcher artifacts after prepare")
            with patch.dict(
                os.environ,
                {
                    "MILVUS_LOW": "http://127.0.0.1:19530",
                    "MILVUS_HIGH": "http://127.0.0.1:19530",
                    "ES_HOSTS": "http://127.0.0.1:9200",
                },
                clear=False,
            ):
                env = build_job_environment(
                    JobEnvironmentSpec(
                        run_id=identity.run_id,
                        history_id=history.history_id,
                        sample_id=launcher.artifacts.history_sample_ids[history.history_id],
                        attempt=1,
                    )
                )
                l2_col = env["MEM_EVAL_MILVUS_COLLECTION"]

                # Not settled while history_build is queued/running or queries remain queued.
                self.assertFalse(launcher.scheduler.is_history_settled(history.history_id))
                history_job = launcher.scheduler.claim("w1", lease_seconds=30.0)
                self.assertIsNotNone(history_job)
                if history_job is None:
                    self.fail("expected history_build job")
                self.assertEqual(history_job.kind, "history_build")
                launcher.scheduler.finish(history_job, status="succeeded")
                self.assertFalse(launcher.scheduler.is_history_settled(history.history_id))
                # pylint: disable=protected-access
                launcher._maybe_release_settled_history(history_job, "succeeded")
                self.assertEqual(clients, {})

                # Complete all query_eval jobs for this history.
                last_query: EvaluationJob | None = None
                while True:
                    query_job = launcher.scheduler.claim("w1", lease_seconds=30.0)
                    if query_job is None:
                        break
                    last_query = query_job
                    launcher.scheduler.finish(query_job, status="succeeded")
                self.assertIsNotNone(last_query)
                if last_query is None:
                    self.fail("expected query_eval job")
                self.assertTrue(launcher.scheduler.is_history_settled(history.history_id))

                # Pre-populate client with only l2 existing (l0/l1 absent).
                def seeded_factory(uri: str) -> _FakeMilvusClient:
                    client = factory(uri)
                    client.existing.add(l2_col)
                    return client

                # pylint: disable=protected-access
                launcher._milvus_releaser = MilvusCollectionReleaser(seeded_factory)
                launcher._maybe_release_settled_history(last_query, "succeeded")
                # Calling twice is idempotent (released once only).
                launcher._maybe_release_settled_history(last_query, "succeeded")
                self.assertEqual(clients["http://127.0.0.1:19530"].released, [l2_col])
                launcher._milvus_releaser.close()
                self.assertTrue(clients["http://127.0.0.1:19530"].closed)

                # Readonly reuse must never release the source run's collections.
                reuse_clients: list[str] = []

                def tracking_factory(uri: str) -> _FakeMilvusClient:
                    reuse_clients.append(uri)
                    return _FakeMilvusClient(uri)

                launcher.reuse_result_root = str(root / "source")
                launcher._released_histories.clear()
                launcher._milvus_releaser = MilvusCollectionReleaser(tracking_factory)
                launcher._maybe_release_settled_history(last_query, "succeeded")
                self.assertEqual(reuse_clients, [])


if __name__ == "__main__":
    unittest.main()
