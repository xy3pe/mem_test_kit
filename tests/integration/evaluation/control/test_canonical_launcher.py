import tempfile
import json
import os
from dataclasses import replace
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from template.evaluation.control.canonical_launcher import (
    CanonicalLauncher,
    CanonicalLauncherError,
    CanonicalRunIdentity,
    CANONICAL_CUTOFFS,
    _source_queries,
    canonical_run_identity_from_payload,
    history_build_path,
    query_manifest_sha256,
    query_result_path,
    selection_digest,
    smoke_selection,
    validate_frozen_selection,
)
from template.evaluation.contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from template.evaluation.contracts.specs import canonical_sha256
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)
from template.evaluation.control.canonical_query_recovery import retry_failed_query
from template.evaluation.storage.artifact_store import ArtifactStore
from template.evaluation.storage.evaluation_jobs import EvaluationJobStore
from template.evaluation.storage.run_store import RunStore
from template.evaluation.scripts.canonical_job_worker import (
    _cleanup_failed_job,
    _ranked_event_sessions,
    _seeds_from_history,
)
from types import SimpleNamespace
from jiuwen_memory.common.type_def import Scope


def _selection(source_id: str) -> SelectedBenchmarkBundle:
    history_id = f"{source_id}:h1"
    event = HistoryEvent(
        event_id=f"{history_id}:e1",
        turn_id="e1",
        session_id=f"{source_id}:s1",
        role="user",
        content="Ada traveled to the French capital.",
        timestamp="2024-01-01T00:00:00+00:00",
    )
    history = HistoryCase(
        history_id=history_id,
        dataset_id=source_id,
        source_version="source-v1",
        context_profile_id="full",
        scope_org=source_id,
        scope_user=history_id,
        events=(event,),
    )
    query = QueryCase(
        query_id=f"{source_id}:q1",
        history_id=history_id,
        question="Where did Ada travel?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single_fact_recall",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="fixture-v1",
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
            reference_answers=("Paris",),
        ),
        evidence_event_ids=(event.event_id,),
        answer_session_ids=(event.session_id,),
    )
    counts = {"single_fact_recall": 1}
    return SelectedBenchmarkBundle(
        source_id=source_id,
        source_version="source-v1",
        mapping_version="mapping-v1",
        context_profile=ContextProfile("full", "full", None),
        sampling_algorithm_version="query-first-balanced-v2",
        histories=(history,),
        queries=(query,),
        diagnostics=SelectionDiagnostics(
            requested_query_count_by_family=counts,
            eligible_query_count_by_family=counts,
            actual_query_count_by_family=counts,
            candidate_history_count_by_family=counts,
            selected_history_count_by_family=counts,
            selected_history_count=1,
            history_reuse_count=0,
            sampling_algorithm_version="query-first-balanced-v2",
            mapping_version="mapping-v1",
            context_profile_id="full",
            random_tie_break_digest="a" * 64,
        ),
    )


class CanonicalLauncherTests(unittest.TestCase):
    def test_identity_binds_method_fingerprint_to_selection_manifest(self):
        payload = {
            "method_fingerprint": "b" * 64,
            "runtime_deployment_id": "deployment-1",
            "method_manifest": {
                "protocol": {
                    "parameters": {
                        "sample_selection_sha256": "c" * 64,
                    }
                }
            },
        }
        identity = canonical_run_identity_from_payload(
            payload,
            run_id="run-1",
            attempt_id="1",
            selection_manifest_sha256="c" * 64,
        )
        self.assertEqual(identity.method_fingerprint, "b" * 64)
        with self.assertRaisesRegex(
            CanonicalLauncherError,
            "selection does not match",
        ):
            canonical_run_identity_from_payload(
                payload,
                run_id="run-1",
                attempt_id="1",
                selection_manifest_sha256="d" * 64,
            )

    def test_query_manifest_uses_source_then_query_id_order(self):
        source_a = _selection("source_a")
        source_b = _selection("source_b")
        first = source_b.queries[0]
        second = replace(first, query_id="source_b:q2")
        source_b = replace(source_b, queries=(second, first))

        rows = _source_queries({"source_b": source_b, "source_a": source_a})

        self.assertEqual(
            [(row["source_id"], row["query_id"]) for row in rows],
            [
                ("source_a", "source_a:q1"),
                ("source_b", "source_b:q1"),
                ("source_b", "source_b:q2"),
            ],
        )

    def test_smoke_selection_keeps_one_evidence_turn_and_query(self):
        source = _selection("source_a")
        history = source.histories[0]
        noise = replace(
            history.events[0],
            event_id="source_a:h1:e2",
            turn_id="e2",
            content="Ada also likes tea.",
        )
        source = replace(
            source,
            histories=(replace(history, events=(noise, history.events[0])),),
        )

        selected = smoke_selection(
            {"source_a": source},
            source_id="source_a",
            history_events=1,
            queries=1,
        )

        self.assertEqual(len(selected["source_a"].histories), 1)
        self.assertEqual(
            selected["source_a"].histories[0].events[0].event_id,
            "source_a:h1:e1",
        )
        self.assertEqual(len(selected["source_a"].queries), 1)

    def test_job_store_names_are_isolated_by_run(self):
        first = CanonicalLauncher._job_environment(
            run_id="run-a", history_id="history-1", sample_id=0, attempt=1
        )
        second = CanonicalLauncher._job_environment(
            run_id="run-b", history_id="history-1", sample_id=0, attempt=1
        )

        self.assertNotEqual(
            first["ES_FULLTEXT_INDEX"], second["ES_FULLTEXT_INDEX"]
        )
        self.assertNotEqual(
            first["MEM2_MILVUS_COLLECTION"], second["MEM2_MILVUS_COLLECTION"]
        )

    def test_history_seed_enables_infer_for_every_turn(self):
        payload = {
            "history": {
                "history_id": "history-1",
                "dataset_id": "source_a",
                "source_version": "source-v1",
                "context_profile_id": "full",
                "scope_org": "source_a",
                "scope_user": "history-1",
                "events": [
                    {
                        "event_id": "event-1",
                        "turn_id": "turn-1",
                        "session_id": "session-1",
                        "role": "user",
                        "content": "Paris is the capital of France.",
                        "metadata": {},
                    }
                ],
                "metadata": {},
            },
            "queries": [],
        }
        seeds = _seeds_from_history(
            payload, Scope(org="run", user="history-1")
        )

        self.assertIs(seeds[0].metadata["infer"], True)
        self.assertNotIn("retain_source", seeds[0].metadata)

    def test_ranked_sessions_align_with_deduplicated_events(self):
        events, sessions = _ranked_event_sessions(
            ["unit-1", "unit-2"],
            {"unit-1": ["event-1"], "unit-2": ["event-1", "event-2"]},
            {"event-1": ["session-1"], "event-2": ["session-2"]},
        )

        self.assertEqual(events, ("event-1", "event-2"))
        self.assertEqual(sessions, (("session-1",), ("session-2",)))

    def test_prepare_enqueues_history_and_query_jobs_idempotently(self):
        selections = {
            "source_a": _selection("source_a"),
            "source_b": _selection("source_b"),
        }

        manifest = {
            "selection_key": "full-fixture-v1",
            "selection_digest": selection_digest(selections),
            "query_manifest_sha256": query_manifest_sha256(selections),
            "sources": {
                source_id: {
                    "bundle_sha256": canonical_sha256(bundle),
                    "history_count": len(bundle.histories),
                    "query_count": len(bundle.queries),
                }
                for source_id, bundle in selections.items()
            },
        }
        validate_frozen_selection(selections, manifest)
        identity = CanonicalRunIdentity(
            run_id="run-1",
            attempt_id="1",
            method_fingerprint="b" * 64,
            deployment_id="deployment-1",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = CanonicalLauncher(
                identity=identity,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                experiment_root=root,
                selections=selections,
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("python", "worker.py"),
                workers=2,
                lease_seconds=30,
            )

            first = launcher.prepare()
            second = launcher.prepare()

            self.assertEqual(first.enqueued, 4)
            self.assertEqual(second.enqueued, 0)
            snapshot = EvaluationJobStore(run_store).snapshot("run-1")
            self.assertEqual(snapshot.queued, 4)
            self.assertEqual(snapshot.running, 0)
            self.assertTrue((root / "artifacts/canonical/selection.json").is_file())
            selection_payload = json.loads(
                (root / "artifacts/canonical/selection.json").read_text(
                    encoding="utf-8"
                )
            )
            for source_id in selections:
                self.assertEqual(
                    selection_payload["source_summaries"][source_id][
                        "qa_prompt_profile_ids"
                    ],
                    [DAILY_NATIVE_PROFILE_ID],
                )
            for bundle in selections.values():
                history = bundle.histories[0]
                history_path = first.artifacts.history_paths[history.history_id]
                self.assertTrue((root / "artifacts" / history_path).is_file())
                query = bundle.queries[0]
                query_payload = json.loads(
                    (
                        root / "artifacts" / first.artifacts.query_paths[query.query_id]
                    ).read_text(encoding="utf-8")
                )
                self.assertEqual(
                    query_payload["query"]["evaluation"]["qa_prompt_profile_id"],
                    DAILY_NATIVE_PROFILE_ID,
                )
                self.assertTrue(history_build_path(history.history_id).startswith("canonical/"))

    def test_execute_job_sets_business_audit_path(self):
        selections = {"source_a": _selection("source_a")}
        identity = CanonicalRunIdentity(
            run_id="run-1",
            attempt_id="1",
            method_fingerprint="b" * 64,
            deployment_id="deployment-1",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = CanonicalLauncher(
                identity=identity,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                experiment_root=root,
                selections=selections,
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("python", "worker.py"),
                workers=1,
                lease_seconds=30,
            )
            launcher.prepare()
            job = EvaluationJobStore(run_store).list_jobs("run-1")[0]
            with patch.dict(
                os.environ,
                {"CANONICAL_MEMORY_CONFIG": "/tmp/memory.yml"},
            ), patch(
                "template.evaluation.control.canonical_launcher.subprocess.run",
                return_value=Mock(returncode=0),
            ) as run:
                launcher._execute_job(job)
            audit_path = (
                root
                / "canonical-worker"
                / job.kind
                / job.job_id
                / "api_audit.jsonl"
            )
            self.assertEqual(
                run.call_args.kwargs["env"]["LME_CLIENT_API_AUDIT_PATH"],
                str(audit_path),
            )

    def test_retry_resumes_only_failed_query_and_republishes_report(self):
        bundle = _selection("source_a")
        query = bundle.queries[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "runtime/run_store.sqlite3"
            store = RunStore(database)
            artifacts = ArtifactStore(root / "artifacts")
            options = dict(
                identity=CanonicalRunIdentity("run-1", "1", "b" * 64, "deployment-1"),
                run_store=store,
                artifact_store=artifacts,
                experiment_root=root,
                selections={"source_a": bundle},
                frozen_manifest_sha256="c" * 64,
                job_worker_command=("python", "worker.py"),
                workers=1,
                lease_seconds=30,
            )
            launcher = CanonicalLauncher(**options)
            launcher.prepare()
            history_job = launcher.job_store.claim("run-1", "test", 30)
            launcher.job_store.finish(history_job, "succeeded")
            artifacts.put_json(history_build_path(query.history_id), {
                "history_id": query.history_id, "source_id": "source_a",
            })

            def fail_once(job):
                output = root / "canonical-worker/query_eval" / job.job_id
                output.mkdir(parents=True)
                (output / "outcome.json").write_text(json.dumps({
                    "status": "failed", "failure_class": "ModelCallError",
                }))
                (output / "worker.log").write_text("first execution failed\n")
                (output / "api_audit.jsonl").write_text(json.dumps({
                    "event": "model_call_attempt", "stage": "answer",
                    "query_id": query.query_id, "status": "error",
                    "http_status": 429, "failure_class": "rate_limited",
                }) + "\n")
                return "failed"

            with patch.object(launcher, "_execute_job", side_effect=fail_once):
                self.assertFalse(launcher.run().complete)
            retry_failed_query(
                experiment_root=root, artifact_root=artifacts.root,
                run_store_path=database, run_id="run-1", query_id=query.query_id,
                apply=True,
            )
            resumed = CanonicalLauncher(**options)

            def succeed(job):
                self.assertEqual((job.kind, job.query_id), ("query_eval", query.query_id))
                artifacts.put_json(query_result_path(query.query_id), {
                    "cutoffs": {str(k): {"evaluation": {
                        "query_id": query.query_id, "source_id": "source_a",
                        "history_id": query.history_id,
                        "canonical_family": query.canonical_family.value,
                        "raw_family": query.raw_family, "protocol_id": "fixture-v1",
                        "context_profile_id": "full", "feature_arm": "TS",
                        "top_k": k, "status": "succeeded", "judge_passed": True,
                        "primary_metric_name": "qa_accuracy", "primary_metric_value": 1.0,
                    }} for k in CANONICAL_CUTOFFS}
                })
                return "succeeded"

            with patch.object(resumed, "_execute_job", side_effect=succeed) as execute:
                self.assertTrue(resumed.run().complete)
            execute.assert_called_once()
            self.assertTrue((root / "EXPERIMENT_COMPLETE").exists())
            self.assertFalse((root / "EXPERIMENT_FAILED").exists())
            self.assertEqual(len(list((root / "runtime/retry-history").glob("*/report.json"))), 1)
            self.assertEqual(store.get_run("run-1").status, "completed")

    def test_failed_history_job_cleans_allocated_store(self):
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
                "template.evaluation.scripts.canonical_job_worker.MemoryStoreLifecycle",
                return_value=lifecycle,
            ):
                result = _cleanup_failed_job(
                    args,
                    outcome_status="failed",
                    failure_class="ModelCallError",
                )
            self.assertTrue(result["attempted"])
            self.assertEqual(
                result["results"],
                [{"memory_store_id": "store-1", "ok": True}],
            )
            self.assertEqual(
                lifecycle.cleanup_failed_attempt.call_args.kwargs["sample_id"],
                7,
            )

    def test_frozen_selection_mismatch_fails_closed(self):
        selections = {"source_a": _selection("source_a")}
        with self.assertRaises(CanonicalLauncherError):
            validate_frozen_selection(
                selections,
                {
                    "selection_key": "daily-v1",
                    "selection_digest": "0" * 64,
                    "query_manifest_sha256": query_manifest_sha256(selections),
                    "sources": {},
                },
            )


if __name__ == "__main__":
    unittest.main()
