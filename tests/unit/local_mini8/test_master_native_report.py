"""Unit tests for daily_report compatibility with master native multi-SUT run directories."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LOCAL_MINI8 = _REPO_ROOT / "local-mini8"
if str(_LOCAL_MINI8) not in sys.path:
    sys.path.insert(0, str(_LOCAL_MINI8))

import daily_report
import daily_summary


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


def _write_common_fixtures(
    run_dir: Path, *, selection_digest: str, method_fingerprint: str
) -> None:
    canonical = run_dir / "artifacts" / "canonical"
    _write_json(
        canonical / "selection.json",
        {
            "schema_version": 1,
            "run_id": f"native-{run_dir.name}",
            "attempt_id": "att-1",
            "method_fingerprint": method_fingerprint,
            "deployment_id": "dep-native-1",
            "frozen_manifest_sha256": "f" * 64,
            "selection_digest": selection_digest,
            "query_manifest_sha256": "a" * 64,
            "history_paths": {"h1": "canonical/histories/h1.json"},
            "query_paths": {
                "q1": "canonical/queries/q1.json",
                "q2": "canonical/queries/q2.json",
            },
            "history_sample_ids": {"h1": 1},
        },
    )
    _write_json(
        canonical / "histories" / "h1.json",
        {
            "schema_version": 2,
            "source_id": "locomo_refined",
            "sample_id": 1,
            "history": {
                "history_id": "h1",
                "events": [
                    {
                        "event_id": "e1",
                        "session_id": "s1",
                        "turn_id": "t1",
                        "role": "user",
                        "timestamp": "2026-01-01T10:00:00+00:00",
                        "content": "My favorite fruit is mango.",
                    },
                    {
                        "event_id": "e2",
                        "session_id": "s1",
                        "turn_id": "t2",
                        "role": "user",
                        "timestamp": "2026-01-02T10:00:00+00:00",
                        "content": "I moved to Kyoto in March 2026.",
                    },
                ],
            },
        },
    )
    _write_json(
        canonical / "queries" / "q1.json",
        {
            "schema_version": 2,
            "source_id": "locomo_refined",
            "history_id": "h1",
            "query": {
                "query_id": "q1",
                "history_id": "h1",
                "canonical_family": "single_hop",
                "raw_family": "single_hop",
                "question": "What is my favorite fruit?",
                "question_time": "2026-02-01T00:00:00+00:00",
                "evidence_event_ids": ["e1"],
                "answer_session_ids": ["s1"],
                "evaluation": {
                    "reference_answers": ["mango"],
                },
            },
        },
    )
    _write_json(
        canonical / "queries" / "q2.json",
        {
            "schema_version": 2,
            "source_id": "locomo_refined",
            "history_id": "h1",
            "query": {
                "query_id": "q2",
                "history_id": "h1",
                "canonical_family": "temporal",
                "raw_family": "temporal",
                "question": "Where did I move in March 2026?",
                "question_time": "2026-04-01T00:00:00+00:00",
                "evidence_event_ids": ["e2"],
                "answer_session_ids": ["s1"],
                "evaluation": {
                    "reference_answers": ["Kyoto"],
                },
            },
        },
    )
    _write_json(
        run_dir / "runtime" / "canonical-launcher.json",
        {
            "run_id": f"native-{run_dir.name}",
            "status": "succeeded",
            "started_at": "2026-12-01T02:00:00+00:00",
            "finished_at": "2026-12-01T02:05:00+00:00",
        },
    )


def _build_native_jiuwen_run(run_dir: Path, *, selection_digest: str) -> None:
    _write_common_fixtures(
        run_dir,
        selection_digest=selection_digest,
        method_fingerprint="fp-jiuwen-st",
    )
    _write_json(
        run_dir / "identity.json",
        {
            "method_fingerprint": "fp-jiuwen-st",
            "runtime_deployment_id": "dep-native-1",
            "release_identity": {
                "sut_commit_sha": "sut-sha-1234",
                "kit_commit_sha": "kit-sha-5678",
            },
            "method_manifest": {
                "memory": {"memory_id": "jiuwen", "version": "sut-sha-1234"},
                "protocol": {"parameters": {}},
            },
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "history-builds" / "h1.json",
        {
            "schema_version": 2,
            "history_id": "h1",
            "source_id": "locomo_refined",
            "key2ids": {"e1": ["u1"], "e2": ["u2"]},
            "persisted_units": [
                {
                    "id": "u1",
                    "segments": [{"content": "User likes mango."}],
                    "system_metadata": {"session_id": "s1", "turn_id": "t1"},
                },
                {
                    "id": "u2",
                    "segments": [{"content": "User moved to Kyoto in March 2026."}],
                    "system_metadata": {"session_id": "s1", "turn_id": "t2"},
                },
            ],
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "retrievals" / "q2-top50.json",
        {
            "schema_version": 1,
            "query_id": "q2",
            "history_id": "h1",
            "requested_top_n": 50,
            "ranked_items": [
                {"unit_id": "u1", "content": "User likes mango.", "score": 0.42}
            ],
            "events_by_item": [["e1"]],
            "context_session_ids": [["s1"]],
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "query-results" / "q1.json",
        {
            "schema_version": 4,
            "query_id": "q1",
            "history_id": "h1",
            "cutoffs": {
                "50": {
                    "retrieval": {
                        "status": "succeeded",
                        "public_wall_ms": 120.0,
                        "ranked_items": [
                            {
                                "unit_id": "u1",
                                "content": "User likes mango.",
                                "score": 0.95,
                            }
                        ],
                        "events_by_item": [["e1"]],
                        "context_session_ids": [["s1"]],
                    },
                    "answer": {"answer": "mango"},
                    "judge": {"passed": True, "rationale": "Exact match."},
                    "evaluation": {
                        "query_id": "q1",
                        "history_id": "h1",
                        "source_id": "locomo_refined",
                        "feature_arm": "jiuwen-st",
                        "status": "succeeded",
                        "retrieval_status": "succeeded",
                        "qa_status": "succeeded",
                        "primary_metric_name": "llm_judge_accuracy",
                        "primary_metric_value": 1.0,
                        "metrics": {
                            "memory_retrieval_e2e_wall_ms": 120.0,
                            "answer_latency_ms": 400.0,
                            "judge_latency_ms": 300.0,
                            "retrieved_context_count": 1,
                        },
                    },
                }
            },
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "query-results" / "q2.json",
        {
            "schema_version": 4,
            "query_id": "q2",
            "history_id": "h1",
            "cutoffs": {
                "50": {
                    "retrieval": {
                        "status": "succeeded",
                        "artifact_path": "canonical/retrievals/q2-top50.json",
                        "public_wall_ms": 150.0,
                    },
                    "answer": {"answer": "I do not know."},
                    "judge": {"passed": False, "rationale": "Missing Kyoto."},
                    "evaluation": {
                        "query_id": "q2",
                        "history_id": "h1",
                        "source_id": "locomo_refined",
                        "feature_arm": "jiuwen-st",
                        "status": "succeeded",
                        "retrieval_status": "succeeded",
                        "qa_status": "succeeded",
                        "primary_metric_name": "llm_judge_accuracy",
                        "primary_metric_value": 0.0,
                        "metrics": {
                            "memory_retrieval_e2e_wall_ms": 150.0,
                            "answer_latency_ms": 450.0,
                            "judge_latency_ms": 280.0,
                            "retrieved_context_count": 1,
                        },
                    },
                }
            },
        },
    )
    _write_json(
        run_dir / "canonical-worker" / "history_build" / "hb1" / "add_metrics.json",
        {"history_id": "h1", "status": "completed", "wall_ms": 2500.0},
    )
    _write_jsonl(
        run_dir / "canonical-worker" / "history_build" / "hb1" / "api_audit.jsonl",
        [
            {
                "event": "model_call_attempt",
                "stage": "extract",
                "status": "success",
                "http_status": 200,
                "cache_status": "miss",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "total_tokens": 150,
                },
                "elapsed_ms": 800.0,
            },
            {
                "event": "model_call_attempt",
                "stage": "extract",
                "status": "success",
                "http_status": 200,
                "cache_status": "hit",
                "usage": {
                    "prompt_tokens": 80,
                    "completion_tokens": 20,
                    "total_tokens": 100,
                },
                "elapsed_ms": 5.0,
            },
            {
                "event": "model_call_attempt",
                "stage": "embedding",
                "status": "success",
                "cache_status": "miss",
                "input_count": 2,
                "usage": {"prompt_tokens": 40, "total_tokens": 40},
                "elapsed_ms": 60.0,
            },
        ],
    )
    _write_json(
        run_dir / "canonical-worker" / "query_eval" / "qe1" / "query_execution.json",
        {
            "schema_version": 4,
            "query_id": "q1",
            "history_id": "h1",
            "status": "succeeded",
        },
    )
    _write_jsonl(
        run_dir / "canonical-worker" / "query_eval" / "qe1" / "api_audit.jsonl",
        [
            {
                "event": "model_call_attempt",
                "stage": "embedding",
                "status": "success",
                "cache_status": "hit",
                "input_count": 1,
                "usage": {"prompt_tokens": 10, "total_tokens": 10},
                "elapsed_ms": 2.0,
            },
            {
                "event": "model_call_attempt",
                "stage": "answer",
                "status": "success",
                "http_status": 200,
                "cache_status": "miss",
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 30,
                    "total_tokens": 230,
                },
                "elapsed_ms": 400.0,
            },
            {
                "event": "model_call_attempt",
                "stage": "judge",
                "status": "success",
                "http_status": 200,
                "cache_status": "hit",
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 15,
                    "total_tokens": 135,
                },
                "elapsed_ms": 4.0,
            },
        ],
    )
    _write_jsonl(
        run_dir / "canonical-worker" / "query_eval" / "qe2" / "api_audit.jsonl",
        [
            {
                "event": "model_call_attempt",
                "stage": "answer",
                "status": "success",
                "http_status": 200,
                "cache_status": "miss",
                "history_id": "h1",
                "query_id": "q2",
                "usage": {
                    "prompt_tokens": 180,
                    "completion_tokens": 20,
                    "total_tokens": 200,
                },
                "elapsed_ms": 450.0,
            }
        ],
    )


def _build_native_resurface_run(run_dir: Path, *, selection_digest: str) -> None:
    _write_common_fixtures(
        run_dir,
        selection_digest=selection_digest,
        method_fingerprint="fp-resurface",
    )
    _write_json(
        run_dir / "identity.json",
        {
            "method_fingerprint": "fp-resurface",
            "runtime_deployment_id": "dep-native-1",
            "release_identity": {
                "sut_commit_sha": "resurf-999",
                "kit_commit_sha": "kit-sha-5678",
            },
            "method_manifest": {
                "memory": {"memory_id": "resurface", "version": "resurf-999"},
                "protocol": {
                    "parameters": {
                        "memory_sut": {
                            "kind": "resurface",
                            "name": "Resurface",
                            "repository": "https://example.com/resurface.git",
                            "commit": "resurf-999",
                        }
                    }
                },
            },
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "history-builds" / "h1.json",
        {
            "schema_version": 2,
            "history_id": "h1",
            "source_id": "locomo_refined",
            "sut_spec": {
                "kind": "resurface",
                "name": "Resurface",
                "repository": "https://example.com/resurface.git",
                "commit": "resurf-999",
            },
            "key2ids": {},
            "persisted_units": [],
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "query-results" / "q1.json",
        {
            "schema_version": 4,
            "query_id": "q1",
            "history_id": "h1",
            "cutoffs": {
                "50": {
                    "retrieval": {
                        "status": "succeeded",
                        "public_wall_ms": 95.0,
                        "ranked_items": [
                            {
                                "native_id": "rs-rec-1",
                                "content": "My favorite fruit is mango.",
                                "score": 0.91,
                                "source_event_ids": ["e1"],
                                "source_session_ids": ["s1"],
                                "provenance_status": "available",
                            }
                        ],
                    },
                    "answer": {"answer": "mango"},
                    "judge": {"passed": True, "rationale": "Exact match."},
                    "evaluation": {
                        "query_id": "q1",
                        "history_id": "h1",
                        "source_id": "locomo_refined",
                        "feature_arm": "resurface",
                        "status": "succeeded",
                        "retrieval_status": "succeeded",
                        "qa_status": "succeeded",
                        "primary_metric_name": "llm_judge_accuracy",
                        "primary_metric_value": 1.0,
                        "metrics": {
                            "memory_retrieval_e2e_wall_ms": 95.0,
                            "answer_latency_ms": 310.0,
                            "judge_latency_ms": 210.0,
                            "retrieved_context_count": 1,
                        },
                    },
                }
            },
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "query-results" / "q2.json",
        {
            "schema_version": 4,
            "query_id": "q2",
            "history_id": "h1",
            "cutoffs": {
                "50": {
                    "retrieval": {
                        "status": "succeeded",
                        "public_wall_ms": 88.0,
                        "contents": ["I moved to Kyoto in March 2026."],
                        "ranked_unit_ids": ["rs-rec-2"],
                        "events_by_item": [["e2"]],
                        "context_session_ids": [["s1"]],
                    },
                    "answer": {"answer": "Kyoto"},
                    "judge": {"passed": True, "rationale": "Correct."},
                    "evaluation": {
                        "query_id": "q2",
                        "history_id": "h1",
                        "source_id": "locomo_refined",
                        "feature_arm": "resurface",
                        "status": "succeeded",
                        "retrieval_status": "succeeded",
                        "qa_status": "succeeded",
                        "primary_metric_name": "llm_judge_accuracy",
                        "primary_metric_value": 1.0,
                        "metrics": {
                            "memory_retrieval_e2e_wall_ms": 88.0,
                            "answer_latency_ms": 290.0,
                            "judge_latency_ms": 190.0,
                            "retrieved_context_count": 1,
                        },
                    },
                }
            },
        },
    )
    _write_json(
        run_dir / "canonical-worker" / "history_build" / "hb1" / "add_metrics.json",
        {
            "history_id": "h1",
            "status": "completed",
            "wall_ms": 1400.0,
            "observations": [
                {
                    "work_kind": "embedding",
                    "state": "succeeded",
                    "usage_status": "upstream",
                    "usage": {"prompt_tokens": 55, "total_tokens": 55},
                    "duration_ms": 40.0,
                },
                {
                    "work_kind": "native_operation",
                    "state": "succeeded",
                    "usage_status": "not_applicable",
                    "usage": {},
                    "duration_ms": 20.0,
                },
            ],
        },
    )
    _write_jsonl(
        run_dir / "canonical-worker" / "query_eval" / "qe1" / "api_audit.jsonl",
        [
            {
                "event": "model_call_attempt",
                "stage": "answer",
                "status": "success",
                "http_status": 200,
                "cache_status": "miss",
                "history_id": "h1",
                "query_id": "q1",
                "usage": {
                    "prompt_tokens": 150,
                    "completion_tokens": 10,
                    "total_tokens": 160,
                },
                "elapsed_ms": 310.0,
            }
        ],
    )


class TestMasterNativeReportCompatibility(unittest.TestCase):
    def test_master_native_jiuwen_run_full_report_and_api_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "2026-12-01" / "jiuwen_st_run"
            _build_native_jiuwen_run(run_dir, selection_digest="deadbeef1234567890")

            self.assertEqual(daily_report.detect_subject_type(run_dir), "agent_memory")
            report, paths = daily_report.generate_report_for_run(run_dir)

            for key in ("json_path", "markdown_path", "html_path"):
                self.assertTrue(Path(paths[key]).is_file())

            s1 = report["1_test_subject"]
            self.assertEqual(s1["subject_id"], "agent_memory")
            self.assertEqual(s1["subject_name"], "Agent Memory")
            self.assertEqual(s1["subject_type"], "agent_memory")
            self.assertEqual(s1["commit"], "sut-sha-1234")
            self.assertEqual(s1["kit_commit"], "kit-sha-5678")
            self.assertEqual(s1["selection"]["selection_key"], "canonical-deadbeef1234")
            self.assertEqual(s1["selection"]["selection_digest"], "deadbeef1234567890")

            s2 = report["2_config_group"]
            self.assertEqual(s2["config_group"], "jiuwen-st")
            self.assertEqual(s2["method_fingerprint"], "fp-jiuwen-st")
            self.assertEqual(s2["deployment_id"], "dep-native-1")

            s3 = report["3_question_results_and_accuracy"]
            self.assertEqual(s3["overall_accuracy"]["planned_questions"], 2)
            self.assertEqual(s3["overall_accuracy"]["succeeded_questions"], 2)
            self.assertAlmostEqual(
                s3["overall_accuracy"]["overall_mean_score_percent"], 50.0
            )
            by_q = {row["query_id"]: row for row in s3["questions"]}
            self.assertEqual(by_q["q1"]["retrieved_contexts"][0]["unit_id"], "u1")
            self.assertIn("mango", by_q["q1"]["retrieved_contexts"][0]["content"])
            # q2 contexts loaded from artifacts/canonical/retrievals/q2-top50.json
            self.assertEqual(by_q["q2"]["retrieved_contexts"][0]["unit_id"], "u1")
            self.assertEqual(by_q["q2"]["diagnosis"]["code"], "retrieval_miss")

            # Section 4 & 6: tokens & cache stats adapted from api_audit.jsonl
            s4 = report["4_question_token_usage_by_stage"]["totals_by_stage"]
            # Upstream LLM: extract miss(150) + answer q1(230) + answer q2(200) = 580
            # Logical LLM: + extract hit(100) + judge hit(135) = 815
            self.assertEqual(s4["all_llm"]["total_tokens"], 580)
            self.assertEqual(s4["all_llm"]["logical_total_tokens"], 815)
            self.assertEqual(s4["all_embedding"]["total_tokens"], 40)

            s5 = report["5_question_duration_by_stage"]["summary"]["by_stage_seconds"]
            self.assertAlmostEqual(s5["history_build"]["total"], 2.5, places=3)

            s6 = report["6_cache_hit_rate_stats"]
            self.assertEqual(s6["llm_cache"]["lookups"], 5)
            self.assertEqual(s6["llm_cache"]["hits"], 2)
            self.assertEqual(s6["llm_cache"]["misses"], 3)
            self.assertAlmostEqual(s6["llm_cache"]["hit_rate_percent"], 40.0)
            self.assertEqual(s6["embedding_cache"]["item_lookups"], 3)
            self.assertEqual(s6["embedding_cache"]["item_hits"], 1)
            self.assertEqual(s6["embedding_cache"]["item_misses"], 2)

    def test_master_native_http_sut_resurface_and_daily_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            date_dir = Path(tmp) / "2026-12-01"
            jiuwen_dir = date_dir / "agent_memory__jiuwen_st__020000"
            resurface_dir = date_dir / "resurface__native__021000"
            digest = "deadbeef1234567890"
            _build_native_jiuwen_run(jiuwen_dir, selection_digest=digest)
            _build_native_resurface_run(resurface_dir, selection_digest=digest)

            daily_report.generate_report_for_run(jiuwen_dir)

            self.assertEqual(
                daily_report.detect_subject_type(resurface_dir), "competitor"
            )
            res_report, _ = daily_report.generate_report_for_run(resurface_dir)

            s1 = res_report["1_test_subject"]
            self.assertEqual(s1["subject_id"], "resurface")
            self.assertEqual(s1["subject_name"], "Resurface")
            self.assertEqual(s1["subject_type"], "competitor")
            self.assertEqual(s1["commit"], "resurf-999")
            self.assertEqual(s1["repository"], "https://example.com/resurface.git")
            self.assertEqual(s1["selection"]["selection_key"], "canonical-deadbeef1234")

            s2 = res_report["2_config_group"]
            self.assertEqual(s2["config_group"], "resurface")
            self.assertEqual(s2["method_fingerprint"], "fp-resurface")

            by_q = {
                row["query_id"]: row
                for row in res_report["3_question_results_and_accuracy"]["questions"]
            }
            # q1 uses EvidenceItem (native_id / source_event_ids / source_session_ids)
            self.assertEqual(by_q["q1"]["retrieved_contexts"][0]["unit_id"], "rs-rec-1")
            self.assertEqual(by_q["q1"]["retrieved_contexts"][0]["event_ids"], ["e1"])
            # q2 uses contents + ranked_unit_ids fallback
            self.assertEqual(by_q["q2"]["retrieved_contexts"][0]["unit_id"], "rs-rec-2")
            self.assertIn("Kyoto", by_q["q2"]["retrieved_contexts"][0]["content"])

            # HTTP SUT build embedding tokens (55) + evaluator QA LLM tokens (160)
            s4 = res_report["4_question_token_usage_by_stage"]["totals_by_stage"]
            self.assertEqual(s4["all_embedding"]["total_tokens"], 55)
            self.assertEqual(s4["all_llm"]["total_tokens"], 160)

            # Combined daily summary across master native jiuwen + resurface runs
            summary, sum_paths = daily_summary.generate_daily_summary(date_dir)
            for key in ("json_path", "markdown_path", "html_path"):
                self.assertTrue(Path(sum_paths[key]).is_file())
            self.assertEqual(len(summary["selection_groups"]), 1)
            group = summary["selection_groups"][0]
            self.assertEqual(group["selection_key"], "canonical-deadbeef1234")
            self.assertEqual(group["subject_count"], 2)
            self.assertEqual(
                set(group["subject_labels"]),
                {"Agent Memory (jiuwen-st)", "Resurface (resurface)"},
            )

    def test_master_native_http_sut_audit_status_and_mnemotree_starwing(self) -> None:
        """Verify _record_sut_query_audit status='succeeded', observation cache_status='miss', and mnemotree/starwing."""
        with tempfile.TemporaryDirectory() as tmp:
            date_dir = Path(tmp) / "2026-12-01"
            digest = "deadbeef1234567890"
            for kind, expected_name in (
                ("mnemotree", "mnemotree"),
                ("starwing", "Starwing"),
            ):
                run_dir = date_dir / f"{kind}__native__030000"
                _build_native_resurface_run(run_dir, selection_digest=digest)
                # Override identity.json, history-builds, and query-results to match this SUT kind
                mid_path = run_dir / "identity.json"
                mid = json.loads(mid_path.read_text(encoding="utf-8"))
                mid["method_fingerprint"] = f"fp-{kind}"
                mid["method_manifest"]["memory"]["memory_id"] = kind
                mid["method_manifest"]["memory"]["version"] = f"{kind}-sha1"
                mid["method_manifest"]["protocol"]["parameters"]["memory_sut"] = {
                    "kind": kind,
                    "name": expected_name,
                    "commit": f"{kind}-sha1",
                    "repository": f"https://example.com/{kind}.git",
                }
                _write_json(mid_path, mid)

                hb_path = run_dir / "artifacts" / "canonical" / "history-builds" / "h1.json"
                hb = json.loads(hb_path.read_text(encoding="utf-8"))
                hb["sut_spec"] = {
                    "kind": kind,
                    "name": expected_name,
                    "commit": f"{kind}-sha1",
                    "repository": f"https://example.com/{kind}.git",
                }
                _write_json(hb_path, hb)

                for qname in ("q1.json", "q2.json"):
                    qp = run_dir / "artifacts" / "canonical" / "query-results" / qname
                    qdoc = json.loads(qp.read_text(encoding="utf-8"))
                    qdoc["cutoffs"]["50"]["evaluation"]["feature_arm"] = kind
                    _write_json(qp, qdoc)

                # ObservedTransport writes usage_status='observed' + metadata.cache_status='miss'
                _write_json(
                    run_dir / "canonical-worker" / "history_build" / "hb1" / "add_metrics.json",
                    {
                        "history_id": "h1",
                        "status": "completed",
                        "wall_ms": 1200.0,
                        "observations": [
                            {
                                "work_kind": "embedding",
                                "state": "succeeded",
                                "usage_status": "observed",
                                "usage": {"prompt_tokens": 60, "total_tokens": 60},
                                "duration_ms": 35.0,
                                "metadata": {"cache_status": "miss"},
                            },
                            {
                                "work_kind": "embedding",
                                "state": "succeeded",
                                "usage_status": "cache",
                                "usage": {"prompt_tokens": 40, "total_tokens": 40},
                                "duration_ms": 5.0,
                                "metadata": {"cache_status": "hit"},
                            },
                        ],
                    },
                )
                # _record_sut_query_audit writes status='succeeded' with no http_status
                _write_jsonl(
                    run_dir / "canonical-worker" / "query_eval" / "qe1" / "api_audit.jsonl",
                    [
                        {
                            "event": "model_call_attempt",
                            "stage": "embedding",
                            "status": "succeeded",
                            "cache_status": "miss",
                            "history_id": "h1",
                            "query_id": "q1",
                            "usage": {"prompt_tokens": 15, "total_tokens": 15},
                            "elapsed_ms": 12.0,
                        },
                        {
                            "event": "model_call_attempt",
                            "stage": "answer",
                            "status": "success",
                            "http_status": 200,
                            "cache_status": "miss",
                            "history_id": "h1",
                            "query_id": "q1",
                            "usage": {
                                "prompt_tokens": 100,
                                "completion_tokens": 10,
                                "total_tokens": 110,
                            },
                            "elapsed_ms": 200.0,
                        },
                    ],
                )

                self.assertEqual(daily_report.detect_subject_type(run_dir), "competitor")
                rep, _ = daily_report.generate_report_for_run(run_dir)
                self.assertEqual(rep["1_test_subject"]["subject_id"], kind)
                self.assertEqual(rep["1_test_subject"]["subject_name"], expected_name)
                # Embedding: 1 cache hit (40 tok) + 1 history miss (60 tok) + 1 query miss (15 tok)
                emb_cache = rep["6_cache_hit_rate_stats"]["embedding_cache"]
                self.assertEqual(emb_cache["item_lookups"], 3)
                self.assertEqual(emb_cache["item_hits"], 1)
                self.assertEqual(emb_cache["item_misses"], 2)
                # status='succeeded' in api_audit must NOT be miscounted as HTTP 500
                emb_stage = rep["4_question_token_usage_by_stage"]["totals_by_stage"][
                    "all_embedding"
                ]
                self.assertEqual(emb_stage["total_tokens"], 75)
                self.assertEqual(emb_stage.get("error_calls", 0), 0)

            summary, sum_paths = daily_summary.generate_daily_summary(date_dir)
            for key in ("json_path", "markdown_path", "html_path"):
                self.assertTrue(Path(sum_paths[key]).is_file())
            self.assertEqual(len(summary["selection_groups"]), 1)
            self.assertEqual(
                set(summary["selection_groups"][0]["subject_labels"]),
                {"mnemotree (mnemotree)", "Starwing (starwing)"},
            )

    def test_legacy_competitor_routing_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_dir = Path(tmp) / "resurface_legacy"
            _write_json(
                legacy_dir / "identity.json", {"system": "resurface", "commit": "old"}
            )
            (legacy_dir / "scores").mkdir(parents=True, exist_ok=True)
            self.assertFalse(daily_report._is_canonical_run_dir(legacy_dir))
            self.assertEqual(daily_report.detect_subject_type(legacy_dir), "competitor")


if __name__ == "__main__":
    unittest.main()
