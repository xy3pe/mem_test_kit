import hashlib
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from template.evaluation.control.canonical_launcher import (
    history_build_path,
    retrieval_snapshot_path,
)
from template.evaluation.control.qa_cutoff_replay import (
    QACutoffReplayError,
    ReplayCase,
    _ranked_event_sessions,
    _snapshot_event_sessions,
    load_qa_cutoff_cases,
    load_ranked_replay_source,
    run_qa_cutoff_replay,
)
from template.evaluation.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_COMPETITION_PROFILE_ID,
    DAILY_NATIVE_PROFILE_ID,
)
from template.evaluation.model_access.llm_call import LLMResult


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _locomo_query(
    query_id: str,
    profile_id: str = DAILY_NATIVE_PROFILE_ID,
) -> QueryCase:
    return QueryCase(
        query_id=query_id,
        history_id="h1",
        question="Where did Ada travel?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="4",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="locomo-refined-v1.0.0",
            qa_prompt_profile_id=profile_id,
            reference_answers=("Paris",),
        ),
    )


def _locomo_case(query: QueryCase) -> ReplayCase:
    return ReplayCase(
        source_run_id="source",
        query=query,
        source_id="locomo_refined",
        context_profile_id="full",
        ranked_unit_ids=("u1",),
        contents=("Ada traveled to Paris.",),
        context_session_ids=(("s1",),),
        key2ids={"e1": ["u1"]},
        key_sessions={"e1": ["s1"]},
        source_query_execution_sha256="a" * 64,
        source_history_build_sha256="b" * 64,
        source_memory_retrieval_e2e_wall_ms=1.0,
        source_storage_recall_wall_ms=0.5,
    )


def _replay_adapters() -> tuple[object, object]:
    answer = _ReplayAdapter(
        LLMResult(
            content="Paris",
            usage={},
            correlation_id="answer",
            cache_status="miss",
            attempts=1,
        )
    )
    judge = _ReplayAdapter(
        LLMResult(
            content='{"label":"CORRECT"}',
            usage={},
            correlation_id="judge",
            cache_status="miss",
            attempts=1,
        )
    )
    return answer, judge


class QACutoffReplayLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.source = Path(self.temporary.name) / "source"
        (self.source / "EXPERIMENT_COMPLETE").parent.mkdir(parents=True)
        (self.source / "EXPERIMENT_COMPLETE").write_text("ok\n", encoding="utf-8")
        _write_json(
            self.source / "report.json",
            {
                "report_kind": "canonical_memory_evaluation",
                "query_count": 2,
                "status_counts": {"succeeded": 2},
                "campaign": {},
            },
        )
        _write_json(
            self.source / "artifacts/canonical/history-builds/history.json",
            {
                "history_id": "h1",
                "schema_version": 2,
                "persisted_units": [
                    {
                        "id": "u1",
                        "segments": [{"content": "memory-one"}],
                    },
                    {
                        "id": "u2",
                        "segments": [{"content": "memory-two"}],
                    },
                    {
                        "id": "u3",
                        "segments": [{"content": "memory-three"}],
                    },
                ],
                "key2ids": {"event-1": ["u1"], "event-2": ["u2"]},
                "key_sessions": {
                    "event-1": ["session-1"],
                    "event-2": ["session-2"],
                },
            },
        )
        for query_id, order in (("q1", 0), ("q2", 1)):
            _write_json(
                self.source / f"artifacts/canonical/queries/{query_id}.json",
                {
                    "source_id": "dataset",
                    "schema_version": 2,
                    "context_profile_id": "profile",
                    "history_id": "h1",
                    "query": {
                        "query_id": query_id,
                        "history_id": "h1",
                        "question": f"question-{query_id}",
                        "canonical_family": "single_fact_recall",
                        "raw_family": "single-session-user",
                        "response_contract": "open_ended",
                        "question_time": None,
                        "evaluation": {
                            "profile_id": "longmemeval-cleaned-2025-09",
                            "qa_prompt_profile_id": DAILY_NATIVE_PROFILE_ID,
                            "reference_answers": ["answer"],
                            "rubric_items": [],
                            "answer_options": [],
                            "metadata": {},
                        },
                        "evidence_event_ids": ["event-1", "event-2"],
                        "answer_session_ids": ["session-1"],
                        "tags": {},
                        "metadata": {},
                    },
                },
            )
            cutoffs = {}
            for cutoff in (1, 2, 3):
                artifact_path = retrieval_snapshot_path(query_id, cutoff)
                artifact = self.source / "artifacts" / artifact_path
                _write_json(
                    artifact,
                    {
                        "schema_version": 1,
                        "query_id": query_id,
                        "history_id": "h1",
                        "status": "succeeded",
                        "requested_top_n": cutoff,
                        "returned_count": cutoff,
                        "public_wall_ms": float(cutoff),
                        "storage_recall_wall_ms": 0.5,
                        "ranked_unit_ids": ["u1", "u2", "u3"][:cutoff],
                        "ranked_items": [],
                        "contents": [
                            "memory-one",
                            "memory-two",
                            "memory-three",
                        ][:cutoff],
                        "events_by_item": [["event-1"], ["event-2"], []][
                            :cutoff
                        ],
                        "context_session_ids": [
                            ["session-1"],
                            ["session-2"],
                            [],
                        ][:cutoff],
                    },
                )
                cutoffs[str(cutoff)] = {
                    "retrieval": {
                        "status": "succeeded",
                        "requested_top_n": cutoff,
                        "artifact_path": artifact_path,
                        "artifact_sha256": hashlib.sha256(
                            artifact.read_bytes()
                        ).hexdigest(),
                    }
                }
            _write_json(
                self.source
                / f"canonical-worker/query_eval/job-{order}/query_execution.json",
                {
                    "query_id": query_id,
                    "history_id": "h1",
                    "schema_version": 4,
                    "cutoffs": cutoffs,
                },
            )
            _write_json(
                self.source / f"artifacts/canonical/query-results/{query_id}.json",
                {
                    "schema_version": 2,
                    "evaluation": {
                        "query_id": query_id,
                        "metrics": {
                            "memory_retrieval_e2e_wall_ms": 2.0,
                            "storage_recall_wall_ms": 0.25,
                        },
                    }
                },
            )

    def test_loads_complete_ranked_contexts_without_reordering(self) -> None:
        cases = load_qa_cutoff_cases(self.source, cutoffs=(1, 2, 3))
        self.assertEqual([case.query.query_id for case in cases], ["q1", "q2"])
        self.assertEqual(
            cases[0].contents,
            ("memory-one", "memory-two", "memory-three"),
        )
        self.assertEqual(
            cases[0].context_session_ids,
            (("session-1",), ("session-2",), ()),
        )
        self.assertEqual(cases[0].ranked_unit_ids, ("u1", "u2", "u3"))

    def test_allows_failed_source_only_with_explicit_opt_in(self) -> None:
        (self.source / "EXPERIMENT_COMPLETE").unlink()
        (self.source / "EXPERIMENT_FAILED").write_text(
            "failed\n", encoding="utf-8"
        )
        _write_json(
            self.source / "report.json",
            {
                "report_kind": "canonical_memory_evaluation",
                "query_count": 2,
                "status_counts": {"succeeded": 1, "failed": 1},
                "campaign": {},
            },
        )

        with self.assertRaisesRegex(
            QACutoffReplayError, "source run is not complete"
        ):
            load_qa_cutoff_cases(self.source, cutoffs=(1,))

        cases = load_qa_cutoff_cases(
            self.source,
            cutoffs=(1,),
            allow_failed_source=True,
        )
        self.assertEqual(
            [case.query.query_id for case in cases],
            ["q1", "q2"],
        )

    def test_loads_separated_canonical_artifact_root(self) -> None:
        artifact_root = self.source.parent / "artifacts"
        shutil.move(str(self.source / "artifacts"), artifact_root)

        cases = load_qa_cutoff_cases(
            self.source,
            cutoffs=(1,),
            artifact_root=artifact_root,
        )
        self.assertEqual(len(cases), 2)

    def test_accepts_readonly_reuse_history_build(self) -> None:
        path = self.source / "artifacts/canonical/history-builds/history.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema_version"] = 3
        payload["build_mode"] = "readonly_reuse"
        _write_json(path, payload)

        cases = load_qa_cutoff_cases(self.source, cutoffs=(1,))
        self.assertEqual(len(cases), 2)

    def test_rejects_cutoff_above_available_ranked_units(self) -> None:
        with self.assertRaisesRegex(
            QACutoffReplayError, "no retrieval for top10"
        ):
            load_qa_cutoff_cases(self.source, cutoffs=(10,))

    def test_rejects_legacy_query_schema_and_tampered_retrieval(self) -> None:
        path = (
            self.source
            / "canonical-worker/query_eval/job-0/query_execution.json"
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema_version"] = 3
        _write_json(path, payload)
        with self.assertRaisesRegex(
            QACutoffReplayError, "schema is not v4"
        ):
            load_qa_cutoff_cases(self.source, cutoffs=(1,))

        payload["schema_version"] = 4
        _write_json(path, payload)
        artifact = (
            self.source
            / "artifacts"
            / payload["cutoffs"]["1"]["retrieval"]["artifact_path"]
        )
        artifact.write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(
            QACutoffReplayError, "artifact hash differs"
        ):
            load_qa_cutoff_cases(self.source, cutoffs=(1,))

    def test_ranked_event_sessions_preserve_first_unit_order(self) -> None:
        events, sessions = _ranked_event_sessions(
            ["u2", "u1"],
            {"u1": ["event-1"], "u2": ["event-2"]},
            {"event-1": ["s1"], "event-2": ["s2"]},
        )
        self.assertEqual(events, ("event-2", "event-1"))
        self.assertEqual(sessions, (("s2",), ("s1",)))

    def test_ranked_snapshot_keeps_temporal_text_and_excludes_missing_query(self):
        artifacts = self.source / "artifacts"
        paths = {qid: f"canonical/queries/{qid}.json" for qid in ("q1", "q2")}
        _write_json(artifacts / "canonical/selection.json", {
            "run_id": "source", "query_paths": paths,
        })
        for relative_path in paths.values():
            path = artifacts / relative_path
            row = json.loads(path.read_text())
            row["source_id"] = "longmemeval"
            _write_json(path, row)
        _write_json(artifacts / history_build_path("h1"), {"persisted_units": []})
        workers = self.source / "canonical-worker/query_eval"
        (workers / "job-1/query_execution.json").unlink()
        _write_json(workers / "job-0/query_execution.json", {
            "schema_version": 3,
            "query_id": "q1",
            "history_id": "h1",
            "ranked_unit_ids": ["u2", "u1"],
            "ranked_items": [
                {"unit_id": "u2", "content": "temporal view"},
                {"unit_id": "u1", "content": "ordinary memory"},
            ],
            "events_by_item": [["event-2"], []],
            "context_session_ids": [["session-2"], []],
            "cutoffs": {"200": {"evaluation": {"feature_arm": "TS", "metrics": {
                "memory_retrieval_e2e_wall_ms": 2, "storage_recall_wall_ms": 1,
            }}}},
        })
        source = load_ranked_replay_source(self.source, {})
        self.assertEqual(source.missing, {"longmemeval": ("q2",)})
        (case,) = source.cases
        self.assertEqual(case.contents[:200], ("temporal view", "ordinary memory"))
        self.assertEqual(case.events_by_item, (("event-2",), ()))
        self.assertEqual(case.feature_arm, "TS")

    def test_snapshot_event_sessions_expand_repeated_item_events_once(
        self,
    ) -> None:
        events, sessions = _snapshot_event_sessions(
            (
                ("event-1", "event-2"),
                ("event-2",),
                ("event-3",),
            ),
            (
                ("session-1",),
                ("session-2",),
                ("session-3",),
            ),
        )
        self.assertEqual(events, ("event-1", "event-2", "event-3"))
        self.assertEqual(
            sessions,
            (("session-1",), ("session-1",), ("session-3",)),
        )

    def test_replay_result_records_raw_judge_outputs(self) -> None:
        query = QueryCase(
            query_id="q1",
            history_id="h1",
            question="Where did Ada travel?",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="4",
            response_contract=ResponseContract.OPEN_ENDED,
            evaluation=EvaluationSpec(
                profile_id="locomo-refined-v1.0.0",
                qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
                reference_answers=("Paris",),
            ),
        )
        case = ReplayCase(
            source_run_id="source",
            query=query,
            source_id="locomo_refined",
            context_profile_id="full",
            ranked_unit_ids=("u1",),
            contents=("Ada traveled to Paris.",),
            context_session_ids=(("s1",),),
            key2ids={"e1": ["u1"]},
            key_sessions={"e1": ["s1"]},
            source_query_execution_sha256="a" * 64,
            source_history_build_sha256="b" * 64,
            source_memory_retrieval_e2e_wall_ms=1.0,
            source_storage_recall_wall_ms=0.5,
        )
        answer = _ReplayAdapter(
            LLMResult(
                content="Paris",
                usage={},
                correlation_id="answer",
                cache_status="miss",
                attempts=1,
            )
        )
        judge_raw = '{"label":"CORRECT"}'
        judge = _ReplayAdapter(
            LLMResult(
                content=judge_raw,
                usage={},
                correlation_id="judge",
                cache_status="miss",
                attempts=1,
            )
        )
        output = Path(self.temporary.name) / "replay"
        outcome = run_qa_cutoff_replay(
            (case,),
            (1,),
            output,
            answer,
            judge,
            1,
        )
        self.assertTrue(outcome.ok)
        result_path = next(
            (output / "top1/artifacts/canonical/query-results").glob("*.json")
        )
        payload = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["judge_outputs"], [judge_raw])
        self.assertEqual(payload["evaluation"]["metrics"]["judge_output_count"], 1.0)
        summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["cutoffs"]["1"]["judge_output_count"], 1)
        self.assertEqual(
            summary["cutoffs"]["1"]["observed_cost_query_count"], 1
        )
        profile_manifest = json.loads(
            (output / "qa-prompt-profiles.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            profile_manifest["profiles_by_source"],
            {"locomo_refined": {"q1": DAILY_NATIVE_PROFILE_ID}},
        )

    def test_replay_refuses_to_mix_prompt_profiles_in_one_output(self) -> None:
        query = QueryCase(
            query_id="q1",
            history_id="h1",
            question="Where did Ada travel?",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="4",
            response_contract=ResponseContract.OPEN_ENDED,
            evaluation=EvaluationSpec(
                profile_id="locomo-refined-v1.0.0",
                qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
                reference_answers=("Paris",),
            ),
        )
        daily_case = ReplayCase(
            source_run_id="source",
            query=query,
            source_id="locomo_refined",
            context_profile_id="full",
            ranked_unit_ids=("u1",),
            contents=("Ada traveled to Paris.",),
            context_session_ids=(("s1",),),
            key2ids={"e1": ["u1"]},
            key_sessions={"e1": ["s1"]},
            source_query_execution_sha256="a" * 64,
            source_history_build_sha256="b" * 64,
            source_memory_retrieval_e2e_wall_ms=1.0,
            source_storage_recall_wall_ms=0.5,
        )
        answer = _ReplayAdapter(
            LLMResult(
                content="Paris",
                usage={},
                correlation_id="answer",
                cache_status="miss",
                attempts=1,
            )
        )
        judge = _ReplayAdapter(
            LLMResult(
                content='{"label":"CORRECT"}',
                usage={},
                correlation_id="judge",
                cache_status="miss",
                attempts=1,
            )
        )
        output = Path(self.temporary.name) / "replay-mixed"
        run_qa_cutoff_replay((daily_case,), (1,), output, answer, judge, 1)
        aml_query = replace(
            query,
            evaluation=replace(
                query.evaluation,
                qa_prompt_profile_id=AML_COMPETITION_PROFILE_ID,
            ),
        )
        with self.assertRaisesRegex(
            QACutoffReplayError,
            "different QA prompt profile mapping",
        ):
            run_qa_cutoff_replay(
                (replace(daily_case, query=aml_query),),
                (1,),
                output,
                answer,
                judge,
                1,
            )

    def test_replay_rejects_swapped_query_profile_mapping(self) -> None:
        q1 = _locomo_query("q1")
        q2 = _locomo_query("q2", AML_COMPETITION_PROFILE_ID)
        answer, judge = _replay_adapters()
        output = Path(self.temporary.name) / "replay-swapped"
        outcome = run_qa_cutoff_replay(
            (_locomo_case(q1), _locomo_case(q2)),
            (1,),
            output,
            answer,
            judge,
            1,
        )
        self.assertTrue(outcome.ok)
        with self.assertRaisesRegex(
            QACutoffReplayError,
            "different QA prompt profile mapping",
        ):
            run_qa_cutoff_replay(
                (
                    _locomo_case(
                        replace(
                            q1,
                            evaluation=replace(
                                q1.evaluation,
                                qa_prompt_profile_id=AML_COMPETITION_PROFILE_ID,
                            ),
                        )
                    ),
                    _locomo_case(
                        replace(
                            q2,
                            evaluation=replace(
                                q2.evaluation,
                                qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
                            ),
                        )
                    ),
                ),
                (1,),
                output,
                answer,
                judge,
                1,
            )

    def test_replay_allows_query_subset_with_same_profile_mapping(self) -> None:
        cases = (_locomo_case(_locomo_query("q1")), _locomo_case(_locomo_query("q2")))
        answer, judge = _replay_adapters()
        output = Path(self.temporary.name) / "replay-subset"
        first = run_qa_cutoff_replay(cases, (1,), output, answer, judge, 1)
        second = run_qa_cutoff_replay(
            cases[:1],
            (1,),
            output,
            answer,
            judge,
            1,
            query_ids=("q1",),
        )
        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertEqual(second.skipped[1], 1)
        self.assertEqual(second.completed.get(1, 0), 0)


class _ReplayAdapter:
    def __init__(self, result: LLMResult) -> None:
        self.result = result

    def chat_result(self, messages, **options):
        return self.result


if __name__ == "__main__":
    unittest.main()
