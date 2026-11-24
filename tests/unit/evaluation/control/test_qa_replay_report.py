import csv
import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.control.qa_replay_report import (
    QAReplayReportError,
    generate_qa_replay_report,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _result(query_id: str, source_id: str) -> dict:
    is_longmemeval = source_id == "longmemeval"
    return {
        "schema_version": 2,
        "replay": {
            "source_run_id": "source-run",
            "source_query_execution_sha256": "a" * 64,
            "source_history_build_sha256": "b" * 64,
            "top_k": 10,
        },
        "protocol_binding": {
            "requested_protocol": "protocol.v1",
            "resolved_protocol": "protocol.v1",
            "fallback_reason": None,
            "fallback_source": None,
            "protocol_version": "1",
        },
        "answer": {
            "answer": "INVALID" if not is_longmemeval else "Paris",
            "raw": "raw answer",
            "metadata": {} if is_longmemeval else {"invalid_answer": True},
        },
        "answer_raw": "raw answer",
        "judge": {
            "score": 1.0 if is_longmemeval else 0.0,
            "passed": is_longmemeval,
            "rationale": "rationale",
            "primary_metric_name": "accuracy",
            "primary_metric_value": 1.0 if is_longmemeval else 0.0,
            "metadata": {},
        },
        "judge_outputs": ['{"value":"yes"}'] if is_longmemeval else [],
        "evaluation": {
            "query_id": query_id,
            "source_id": source_id,
            "history_id": "h1",
            "canonical_family": "single_fact_recall",
            "raw_family": "single-session-user",
            "protocol_id": "protocol.v1",
            "context_profile_id": "longmemeval_s",
            "feature_arm": "baseline",
            "top_k": 10,
            "status": "succeeded",
            "ranked_event_ids": ["event-1", "event-3"] if is_longmemeval else [],
            "relevant_event_ids": ["event-1", "event-2"] if is_longmemeval else [],
            "returned_session_ids": [["session-1"], ["session-2"]] if is_longmemeval else [],
            "gold_session_ids": ["session-1"] if is_longmemeval else [],
            "judge_score": 1.0 if is_longmemeval else 0.0,
            "judge_passed": is_longmemeval,
            "primary_metric_name": "accuracy",
            "primary_metric_value": 1.0 if is_longmemeval else 0.0,
            "cache_status": "miss",
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "upstream_requests": 2 if is_longmemeval else 1,
            "latency_ms": 100.0,
            "metrics": {
                "answer_latency_ms": 60.0,
                "judge_latency_ms": 40.0,
                "retrieved_context_count": 10.0,
                "judge_output_count": 1.0 if is_longmemeval else 0.0,
                "source_memory_retrieval_e2e_wall_ms": 3.0,
                "source_storage_recall_wall_ms": 2.0,
            },
        },
    }


class QAReplayReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "replay"
        self.root.mkdir()
        (self.root / "REPLAY_COMPLETE").write_text("ok\n", encoding="utf-8")
        _write_json(
            self.root / "manifest.json",
            {
                "schema_version": 1,
                "replay_kind": "qa_cutoff",
                "source_result": "/source",
                "source_migration_manifest_sha256": "c" * 64,
                "cutoffs": [10],
                "answer_judge_model": "GLM-5.2",
                "answer_judge_thinking_enabled": "false",
                "answer_judge_reasoning_effort": "",
                "token_limit_enabled": False,
            },
        )
        _write_json(
            self.root / "summary.json",
            {
                "schema_version": 2,
                "source_run_id": "source-run",
                "cutoffs": {
                    "10": {
                        "query_count": 2,
                        "status_counts": {"succeeded": 2},
                    }
                },
            },
        )
        result_dir = self.root / "top10/artifacts/canonical/query-results"
        _write_json(result_dir / "q1.json", _result("q1", "longmemeval"))
        _write_json(result_dir / "q2.json", _result("q2", "personamem"))

    def test_exports_csv_details_report_and_run_meta(self) -> None:
        deployment = Path(self.temporary.name) / "deployment"
        identity_path = deployment / ".release/identity.json"
        _write_json(
            identity_path,
            {
                "method_manifest": {
                    "chat_models": {
                        "extract": {
                            "model": "Qwen3.8-Flash",
                            "reasoning_effort": None,
                            "parameters": {"thinking": "disabled"},
                        },
                        "query_rewrite": {
                            "model": "Qwen3.8-Flash",
                            "reasoning_effort": None,
                            "parameters": {"thinking": "disabled"},
                        },
                        "answer": {
                            "model": "outdated-answer-model",
                            "reasoning_effort": "high",
                            "parameters": {"thinking": "enabled"},
                        },
                        "judge": {
                            "model": "outdated-judge-model",
                            "reasoning_effort": "high",
                            "parameters": {"thinking": "enabled"},
                        },
                    }
                }
            },
        )
        result = generate_qa_replay_report(
            self.root,
            source_deployment=deployment,
        )
        self.assertEqual(result.row_count, 2)

        with (self.root / "query_results.csv").open(
            encoding="utf-8", newline=""
        ) as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            [row["query_id"] for row in rows], ["q1", "q2"]
        )
        self.assertEqual(rows[0]["event_recall_at_k"], "0.5")
        self.assertEqual(rows[0]["session_recall_at_k"], "1.0")
        self.assertEqual(rows[1]["event_recall_at_k"], "")
        self.assertEqual(rows[1]["invalid_answer"], "True")

        details = [
            json.loads(line)
            for line in (self.root / "query_details.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        self.assertEqual(len(details), 2)
        self.assertEqual(details[0]["judge_outputs"], ['{"value":"yes"}'])
        self.assertTrue(details[1]["answer"]["metadata"]["invalid_answer"])

        report = json.loads((self.root / "report.json").read_text(encoding="utf-8"))
        markdown = (self.root / "report.md").read_text(encoding="utf-8")
        self.assertIn("| Source | Family | Raw family | Metric | N | top10 |", markdown)
        role_map = {item["role"]: item for item in report["model_roles"]}
        self.assertEqual(role_map["extract"]["model"], "Qwen3.8-Flash")
        self.assertEqual(role_map["extract"]["thinking"], "disabled")
        self.assertEqual(role_map["query_rewrite"]["model"], "Qwen3.8-Flash")
        self.assertEqual(role_map["answer"]["model"], "GLM-5.2")
        self.assertEqual(role_map["judge"]["model"], "GLM-5.2")
        self.assertEqual(role_map["answer"]["thinking"], "disabled")
        self.assertEqual(role_map["judge"]["thinking"], "disabled")
        event = report["event_recall_by_cutoff"]["10"]["overall"]
        self.assertEqual(event["macro_recall"], 0.5)
        self.assertEqual(event["micro_recall"], 0.5)
        self.assertEqual(event["graded_query_count"], 1)
        session = report["session_recall_by_cutoff"]["10"]["overall"]
        self.assertEqual(session["macro_recall"], 1.0)
        self.assertEqual(report["source_query_counts"], {"longmemeval": 1, "personamem": 1})
        self.assertEqual(report["operational_by_cutoff"]["10"]["invalid_answer_count"], 1)

        run_meta = json.loads((self.root / "run_meta.json").read_text(encoding="utf-8"))
        self.assertEqual(run_meta["result_count"], 2)
        self.assertEqual(run_meta["active_task_error_count"], 0)
        self.assertEqual(run_meta["model_roles"], report["model_roles"])
        for artifact in run_meta["artifacts"].values():
            path = self.root / artifact["path"]
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_size, artifact["size_bytes"])

    def test_incomplete_replay_fails_closed(self) -> None:
        (self.root / "REPLAY_COMPLETE").unlink()
        with self.assertRaisesRegex(QAReplayReportError, "replay is not complete"):
            generate_qa_replay_report(self.root)

    def test_formal_output_is_refused(self) -> None:
        formal = Path(self.temporary.name) / "formal"
        formal.mkdir()
        (formal / "EXPERIMENT_COMPLETE").write_text("ok\n", encoding="utf-8")
        with self.assertRaisesRegex(
            QAReplayReportError, "refusing to export into a formal/probe"
        ):
            generate_qa_replay_report(self.root, output_root=formal)

    def test_result_count_mismatch_fails_closed(self) -> None:
        (self.root / "top10/artifacts/canonical/query-results/q2.json").unlink()
        with self.assertRaisesRegex(QAReplayReportError, "result count differs"):
            generate_qa_replay_report(self.root)


if __name__ == "__main__":
    unittest.main()
