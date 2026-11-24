import hashlib
import json
import sqlite3
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from template.evaluation.benchmark.selection import select_query_first
from template.evaluation.control.canonical_launcher import history_build_path
from template.evaluation.control.canonical_query_recovery import (
    _verify_judge_recovery_cache,
    retry_failed_query,
)
from template.evaluation.contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    TaskFamily,
)
from template.evaluation.scripts.canonical_retry import retry_failed_history
from template.evaluation.storage.artifact_store import ArtifactStore
from template.evaluation.storage.evaluation_jobs import EvaluationJobStore
from template.evaluation.storage.run_store import RunStore
from template.evaluation.sut.observer import snapshot_value


def _bundle():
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
    query = QueryCase(
        query_id="q1",
        history_id="h1",
        question="question",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single_fact_recall",
    )
    return select_query_first(
        (history,),
        (query,),
        {"single_fact_recall": 1},
        source_id="fixture",
        source_version="v1",
        mapping_version="map-v1",
        context_profile=ContextProfile("full", "full", None),
        selection_key="test",
    )


class CanonicalRetryTests(unittest.TestCase):
    def test_judge_recovery_requires_the_bad_reply_to_be_absent_from_a_separate_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.sqlite3"
            recovery = Path(directory) / "recovery.sqlite3"
            content = '{"label":"WRONG"}\ntrailing }'
            blob = zlib.compress(json.dumps({
                "choices": [{"message": {"content": content}}],
            }).encode())
            system, user, key = b"s" * 32, b"u" * 32, b"k" * 32
            call = {
                "system_context_sha256": system.hex(),
                "user_input_sha256": user.hex(),
                "output_sha256": hashlib.sha256(content.encode()).hexdigest(),
            }
            with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(recovery)) as clone:
                original.execute(
                    "CREATE TABLE llm_responses (cache_key, profile_id, system_context_sha256, "
                    "user_input_sha256, response_blob)"
                )
                original.execute("INSERT INTO llm_responses VALUES (?,?,?,?,?)", (
                    key, "exact-chat-v1", system, user, blob,
                ))
                original.commit()
                original.backup(clone)
                with self.assertRaisesRegex(ValueError, "isolated cache"):
                    _verify_judge_recovery_cache(source, source, call)
                with self.assertRaisesRegex(ValueError, "remains in the recovery cache"):
                    _verify_judge_recovery_cache(source, recovery, call)
                clone.execute("DELETE FROM llm_responses WHERE cache_key=?", (key,))
                clone.commit()
                self.assertEqual(_verify_judge_recovery_cache(source, recovery, call)["cache_key"], key.hex())
                self.assertEqual(original.execute("SELECT response_blob FROM llm_responses").fetchone(), (blob,))

    def test_query_retry_archives_only_a_verifiable_rate_limit_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifacts = ArtifactStore(root / "artifacts")
            database = root / "runtime/run_store.sqlite3"
            run_store = RunStore(database)
            run_store.register_run("run-1", "a" * 64, "deployment-1", "1")
            jobs = EvaluationJobStore(run_store)
            bundle = _bundle()
            jobs.enqueue_bundle("run-1", bundle)
            history = jobs.claim("run-1", "worker", 30)
            jobs.finish(history, "succeeded")
            query = jobs.claim("run-1", "worker", 30)
            jobs.finish(query, "failed")
            run_store.set_run_status("run-1", "failed")
            artifacts.put_json("canonical/selection.json", {
                "run_id": "run-1", "method_fingerprint": "a" * 64,
                "deployment_id": "deployment-1",
                "query_paths": {"q1": "canonical/queries/q1.json"},
            })
            artifacts.put_json("canonical/queries/q1.json", {
                "history_id": "h1", "source_id": "fixture",
                "query": snapshot_value(bundle.queries[0]),
            })
            artifacts.put_json(history_build_path("h1"), {
                "history_id": "h1", "source_id": "fixture",
            })
            output = root / "canonical-worker/query_eval" / query.job_id
            output.mkdir(parents=True)
            (output / "outcome.json").write_text(json.dumps({
                "status": "failed", "failure_class": "ModelCallError",
            }))
            (output / "worker.log").write_text("original worker log\n")
            launcher = root / "runtime/canonical-launcher.json"
            launcher.write_text(json.dumps({"run_id": "run-1", "status": "failed"}))
            (root / "report.json").write_text("{}")
            (root / "report.md").write_text("# Previous report\n")
            marker = root / "EXPERIMENT_FAILED"
            marker.write_text("failed\n")
            audit = output / "api_audit.jsonl"
            call = {"event": "model_call_attempt", "stage": "judge",
                    "query_id": "q1", "status": "error"}
            audit.write_text(json.dumps(dict(
                call, failure_class="content_policy_rejected", http_status=200
            )) + "\n")
            options = {"experiment_root": root, "artifact_root": artifacts.root,
                       "run_store_path": database, "run_id": "run-1", "query_id": "q1"}
            with self.assertRaisesRegex(ValueError, "content policy rejection"):
                retry_failed_query(**options, apply=True)
            raw = json.dumps(dict(call, failure_class="quota_exceeded", http_status=429)) + "\n"
            audit.write_text(raw)
            preview = retry_failed_query(**options, apply=False)
            self.assertFalse(preview["applied"])
            self.assertTrue(audit.exists())
            self.assertTrue(marker.exists())
            self.assertFalse(Path(preview["archive"]).exists())
            with patch.object(EvaluationJobStore, "requeue_failed_query",
                              side_effect=RuntimeError("transaction rejected")):
                with self.assertRaisesRegex(RuntimeError, "transaction rejected"):
                    retry_failed_query(**options, apply=True)
            self.assertEqual(audit.read_text(), raw)
            self.assertTrue(marker.exists())
            self.assertTrue(launcher.exists())
            applied = retry_failed_query(**options, apply=True)
            self.assertTrue(applied["applied"])
            self.assertEqual((Path(applied["archive"]) / audit.name).read_text(), raw)
            self.assertFalse(audit.exists())
            self.assertFalse(marker.exists())
            saved, = (root / "runtime/retry-history").glob("*/EXPERIMENT_FAILED")
            self.assertEqual(saved.read_text(), "failed\n")
            self.assertEqual((saved.parent / "report.md").read_text(), "# Previous report\n")
            self.assertEqual(jobs.snapshot("run-1").succeeded, 1)
            self.assertEqual(jobs.snapshot("run-1").queued, 1)

    def test_dry_run_does_not_mutate_failed_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifacts = ArtifactStore(root / "artifacts")
            artifacts.put_json(
                "canonical/selection.json",
                {
                    "schema_version": 1,
                    "history_paths": {"h1": "canonical/histories/h1.json"},
                    "query_paths": {"q1": "canonical/queries/q1.json"},
                    "history_sample_ids": {"h1": 7},
                },
            )
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            run_store.register_run(
                "run-1", "a" * 64, "deployment-1", "1", status="failed"
            )
            jobs = EvaluationJobStore(run_store)
            jobs.enqueue_bundle("run-1", _bundle())
            history = jobs.claim("run-1", "worker-1", 30)
            jobs.finish(history, "failed")
            job_id = EvaluationJobStore.job_id("run-1", "history_build", "h1")
            outcome = root / "canonical-worker/history_build" / job_id / "outcome.json"
            outcome.parent.mkdir(parents=True)
            outcome.write_text(
                json.dumps(
                    {"status": "failed", "failure_class": "ModelCallError"}
                ),
                encoding="utf-8",
            )
            lifecycle = Mock()
            lifecycle.cleanup_failed_attempt.return_value = ()
            with patch(
                "template.evaluation.scripts.canonical_retry.MemoryStoreLifecycle",
                return_value=lifecycle,
            ):
                result = retry_failed_history(
                    experiment_root=root,
                    artifact_root=root / "artifacts",
                    run_store_path=root / "runtime/run_store.sqlite3",
                    run_id="run-1",
                    attempt="1",
                    history_id="h1",
                    apply=False,
                )
            self.assertFalse(result["applied"])
            lifecycle.cleanup_failed_attempt.assert_not_called()
            self.assertEqual(
                [job.status for job in jobs.list_jobs("run-1")],
                ["failed", "blocked"],
            )

    def test_confirmed_retry_cleans_then_requeues(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifacts = ArtifactStore(root / "artifacts")
            artifacts.put_json(
                "canonical/selection.json",
                {
                    "schema_version": 1,
                    "history_paths": {"h1": "canonical/histories/h1.json"},
                    "query_paths": {"q1": "canonical/queries/q1.json"},
                    "history_sample_ids": {"h1": 7},
                },
            )
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            run_store.register_run(
                "run-1", "a" * 64, "deployment-1", "1", status="failed"
            )
            jobs = EvaluationJobStore(run_store)
            jobs.enqueue_bundle("run-1", _bundle())
            history = jobs.claim("run-1", "worker-1", 30)
            jobs.finish(history, "failed")
            job_id = EvaluationJobStore.job_id("run-1", "history_build", "h1")
            outcome = root / "canonical-worker/history_build" / job_id / "outcome.json"
            outcome.parent.mkdir(parents=True)
            outcome.write_text(
                json.dumps(
                    {"status": "failed", "failure_class": "ModelCallError"}
                ),
                encoding="utf-8",
            )
            lifecycle = Mock()
            lifecycle.cleanup_failed_attempt.return_value = (
                {"memory_store_id": "store-1", "ok": True},
            )
            with patch(
                "template.evaluation.scripts.canonical_retry.MemoryStoreLifecycle",
                return_value=lifecycle,
            ):
                result = retry_failed_history(
                    experiment_root=root,
                    artifact_root=root / "artifacts",
                    run_store_path=root / "runtime/run_store.sqlite3",
                    run_id="run-1",
                    attempt="1",
                    history_id="h1",
                    apply=True,
                )
            self.assertTrue(result["applied"])
            self.assertEqual(result["requeued_jobs"], 2)
            self.assertEqual(
                {job.status for job in jobs.list_jobs("run-1")},
                {"queued"},
            )


if __name__ == "__main__":
    unittest.main()
