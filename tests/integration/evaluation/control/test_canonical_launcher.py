import tempfile
from dataclasses import replace
import unittest
from pathlib import Path

from template.evaluation.control.canonical_launcher import (
    CanonicalLauncher,
    CanonicalLauncherError,
    CanonicalRunIdentity,
    _source_queries,
    history_build_path,
    query_manifest_sha256,
    selection_digest,
    smoke_selection,
    validate_frozen_selection,
)
from template.evaluation.contracts.benchmark import (
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from template.evaluation.contracts.specs import canonical_sha256
from template.evaluation.storage.artifact_store import ArtifactStore
from template.evaluation.storage.evaluation_jobs import EvaluationJobStore
from template.evaluation.storage.run_store import RunStore
from template.evaluation.scripts.canonical_job_worker import (
    _ranked_event_sessions,
    _seeds_from_history,
)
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
        gold="Paris",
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
                        "metadata": {"retain_source": "false"},
                    }
                ],
                "metadata": {},
            },
            "queries": [],
        }
        seeds = _seeds_from_history(
            payload, Scope(org="run", user="history-1")
        )

        self.assertEqual(seeds[0].metadata["infer"], "true")
        self.assertEqual(seeds[0].metadata["retain_source"], "false")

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
            "selection_key": "daily-v1",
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
            for bundle in selections.values():
                history = bundle.histories[0]
                history_path = first.artifacts.history_paths[history.history_id]
                self.assertTrue((root / "artifacts" / history_path).is_file())
                self.assertTrue(history_build_path(history.history_id).startswith("canonical/"))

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
