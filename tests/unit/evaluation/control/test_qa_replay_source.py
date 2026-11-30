import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.control.qa_cutoff_replay import load_qa_cutoff_cases
from template.evaluation.control.qa_replay_source import (
    QASourceMigrationError,
    prepare_qa_replay_source,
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
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _selection(*, question: str = "Where did Ada travel?") -> dict[str, SelectedBenchmarkBundle]:
    event = HistoryEvent(
        event_id="e1",
        turn_id="t1",
        session_id="s1",
        role="user",
        content="Ada traveled to Paris.",
        timestamp="2024-01-01T00:00:00",
    )
    history = HistoryCase(
        history_id="h1",
        dataset_id="longmemeval",
        source_version="v1",
        context_profile_id="longmemeval_s",
        scope_org="longmemeval",
        scope_user="h1",
        events=(event,),
    )
    query = QueryCase(
        query_id="q1",
        history_id="h1",
        question=question,
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single-session-user",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="longmemeval-cleaned-2025-09",
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
            reference_answers=("Paris",),
        ),
        evidence_event_ids=("e1",),
        answer_session_ids=("s1",),
    )
    counts = {"single_fact_recall": 1}
    return {
        "longmemeval": SelectedBenchmarkBundle(
            source_id="longmemeval",
            source_version="v1",
            mapping_version="m1",
            context_profile=ContextProfile("longmemeval_s", "s", None),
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
                mapping_version="m1",
                context_profile_id="longmemeval_s",
                random_tie_break_digest="a" * 64,
            ),
        )
    }


class QAReplaySourceMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.source = root / "source"
        self.output = root / "replay-source"
        self.source.mkdir()
        (self.source / "EXPERIMENT_COMPLETE").write_text("ok\n", encoding="utf-8")
        _write_json(
            self.source / "report.json",
            {
                "schema_version": 1,
                "report_kind": "canonical_memory_evaluation",
                "query_count": 1,
                "status_counts": {"succeeded": 1},
                "campaign": {"run_id": "legacy-run"},
            },
        )
        _write_json(
            self.source / "artifacts/canonical/history-builds/history.json",
            {
                "schema_version": 1,
                "history_id": "h1",
                "source_id": "longmemeval",
                "persisted_units": [
                    {
                        "id": "u1",
                        "segments": [{"content": "Ada traveled to Paris."}],
                    }
                ],
                "key2ids": {"e1": ["u1"]},
                "key_sessions": {"e1": ["s1"]},
            },
        )
        _write_json(
            self.source / "artifacts/canonical/queries/query.json",
            {
                "schema_version": 1,
                "source_id": "longmemeval",
                "history_id": "h1",
                "context_profile_id": "longmemeval_s",
                "query": {
                    "query_id": "q1",
                    "history_id": "h1",
                    "question": "Where did Ada travel?",
                    "canonical_family": "single_fact_recall",
                    "raw_family": "single-session-user",
                    "response_contract": "open_ended",
                    "gold": "Paris",
                },
            },
        )
        _write_json(
            self.source / "canonical-worker/query_eval/job/query_execution.json",
            {
                "schema_version": 1,
                "query_id": "q1",
                "history_id": "h1",
                "ranked_unit_ids": ["u1"],
                "context_session_ids": [["s1"]],
                "memory_retrieval_e2e_wall_ms": 3.0,
                "storage_recall_wall_ms": 2.0,
            },
        )
        _write_json(
            self.source / "artifacts/canonical/query-results/query.json",
            {
                "schema_version": 1,
                "evaluation": {
                    "query_id": "q1",
                    "metrics": {
                        "memory_retrieval_e2e_wall_ms": 3.0,
                        "storage_recall_wall_ms": 2.0,
                    },
                },
            },
        )

    def test_projects_legacy_retrieval_into_loadable_v4_source(self) -> None:
        summary = prepare_qa_replay_source(
            source_result=self.source,
            output=self.output,
            selections=_selection(),
            required_top_k=1,
        )
        self.assertEqual(summary.query_count, 1)
        cases = load_qa_cutoff_cases(self.output, cutoffs=(1,))
        self.assertEqual(cases[0].query.query_id, "q1")
        self.assertEqual(cases[0].contents, ("Ada traveled to Paris.",))
        self.assertEqual(
            cases[0].query.evaluation.profile_id,
            "longmemeval-cleaned-2025-09",
        )
        history = json.loads(
            (
                self.output
                / "artifacts/canonical/history-builds/history.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(history["schema_version"], 2)
        self.assertEqual(history["migration"]["source_schema_version"], 1)
        query = json.loads(
            (
                self.output / "artifacts/canonical/queries/query.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(query["query"]["evaluation"]["reference_answers"], ["Paris"])
        self.assertNotIn("gold", query["query"])
        report = json.loads(
            (self.output / "report.json").read_text(encoding="utf-8")
        )
        self.assertEqual(report["campaign"]["run_id"], "legacy-run")
        manifest = json.loads(
            (self.output / "migration-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["query_count"], 1)
        self.assertEqual(manifest["source_query_counts"], {"longmemeval": 1})
        self.assertEqual(
            manifest["qa_prompt_profiles"],
            {"longmemeval": [DAILY_NATIVE_PROFILE_ID]},
        )
        self.assertEqual(len(manifest["migration_module_sha256"]), 64)
        legacy = json.loads(
            (
                self.source
                / "artifacts/canonical/history-builds/history.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(legacy["schema_version"], 1)
        self.assertTrue((self.output / "migration-manifest.json").is_file())

    def test_dry_run_does_not_create_output(self) -> None:
        summary = prepare_qa_replay_source(
            source_result=self.source,
            output=self.output,
            selections=_selection(),
            required_top_k=1,
            dry_run=True,
        )
        self.assertTrue(summary.dry_run)
        self.assertFalse(self.output.exists())

    def test_query_semantic_mismatch_fails_before_output(self) -> None:
        with self.assertRaisesRegex(QASourceMigrationError, "changed question"):
            prepare_qa_replay_source(
                source_result=self.source,
                output=self.output,
                selections=_selection(question="A different question"),
                required_top_k=1,
            )
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
