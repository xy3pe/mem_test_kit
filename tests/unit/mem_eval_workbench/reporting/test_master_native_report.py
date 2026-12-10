"""Unit tests for v2 reporting compatibility with master native multi-SUT run directories."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.reporting.daily_report import detect_subject_type, generate_report_for_run
from mem_eval_workbench.reporting.summary import generate_daily_summary


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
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
            "query_paths": {"q1": "canonical/queries/q1.json", "q2": "canonical/queries/q2.json"},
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
                "evaluation": {"reference_answers": ["mango"]},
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
                "evaluation": {"reference_answers": ["Kyoto"]},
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
        run_dir, selection_digest=selection_digest, method_fingerprint="fp-jiuwen-st"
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
            "ranked_items": [{"unit_id": "u1", "content": "User likes mango.", "score": 0.42}],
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
                            {"unit_id": "u1", "content": "User likes mango.", "score": 0.95}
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
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                "elapsed_ms": 800.0,
            },
            {
                "event": "model_call_attempt",
                "stage": "extract",
                "status": "success",
                "http_status": 200,
                "cache_status": "hit",
                "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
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
        {"schema_version": 4, "query_id": "q1", "history_id": "h1", "status": "succeeded"},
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
                "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230},
                "elapsed_ms": 400.0,
            },
            {
                "event": "model_call_attempt",
                "stage": "judge",
                "status": "success",
                "http_status": 200,
                "cache_status": "hit",
                "usage": {"prompt_tokens": 120, "completion_tokens": 15, "total_tokens": 135},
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
                "usage": {"prompt_tokens": 180, "completion_tokens": 20, "total_tokens": 200},
                "elapsed_ms": 450.0,
            }
        ],
    )


def _build_native_http_sut_run(
    run_dir: Path, *, selection_digest: str, kind: str = "resurface", name: str = "Resurface"
) -> None:
    _write_common_fixtures(
        run_dir, selection_digest=selection_digest, method_fingerprint=f"fp-{kind}"
    )
    sut_spec = {
        "kind": kind,
        "name": name,
        "repository": f"https://example.com/{kind}.git",
        "commit": f"{kind}-999",
    }
    _write_json(
        run_dir / "identity.json",
        {
            "method_fingerprint": f"fp-{kind}",
            "runtime_deployment_id": "dep-native-1",
            "release_identity": {"sut_commit_sha": f"{kind}-999", "kit_commit_sha": "kit-sha-5678"},
            "method_manifest": {
                "memory": {"memory_id": kind, "version": f"{kind}-999"},
                "protocol": {"parameters": {"memory_sut": sut_spec}},
            },
        },
    )
    _write_json(
        run_dir / "artifacts" / "canonical" / "history-builds" / "h1.json",
        {
            "schema_version": 2,
            "history_id": "h1",
            "source_id": "locomo_refined",
            "sut_spec": sut_spec,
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
                        "feature_arm": kind,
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
                        "feature_arm": kind,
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
                "usage": {"prompt_tokens": 150, "completion_tokens": 10, "total_tokens": 160},
                "elapsed_ms": 310.0,
            }
        ],
    )


def test_master_native_jiuwen_run_full_report_and_api_audit(tmp_path: Path) -> None:
    run_dir = tmp_path / "2026-12-01" / "jiuwen_st_run"
    _build_native_jiuwen_run(run_dir, selection_digest="deadbeef1234567890")

    assert detect_subject_type(run_dir) == "agent_memory"
    report, paths = generate_report_for_run(run_dir)
    for key in ("json_path", "markdown_path", "html_path"):
        assert Path(paths[key]).is_file()

    s1 = report["1_test_subject"]
    assert s1["subject_id"] == "agent_memory"
    assert s1["commit"] == "sut-sha-1234"
    assert s1["kit_commit"] == "kit-sha-5678"
    assert s1["selection"]["selection_key"] == "canonical-deadbeef1234"

    s2 = report["2_config_group"]
    assert s2["config_group"] == "jiuwen-st"
    assert s2["method_fingerprint"] == "fp-jiuwen-st"

    s3 = report["3_question_results_and_accuracy"]
    assert s3["overall_accuracy"]["planned_questions"] == 2
    assert s3["overall_accuracy"]["overall_mean_score_percent"] == pytest.approx(50.0)
    by_q = {row["query_id"]: row for row in s3["questions"]}
    assert by_q["q1"]["retrieved_contexts"][0]["unit_id"] == "u1"
    assert by_q["q2"]["retrieved_contexts"][0]["unit_id"] == "u1"
    assert by_q["q2"]["diagnosis"]["code"] == "retrieval_miss"

    s4 = report["4_question_token_usage_by_stage"]["totals_by_stage"]
    assert s4["all_llm"]["total_tokens"] == 580
    assert s4["all_llm"]["logical_total_tokens"] == 815
    assert s4["all_embedding"]["total_tokens"] == 40

    s5 = report["5_question_duration_by_stage"]["summary"]["by_stage_seconds"]
    assert s5["history_build"]["total"] == pytest.approx(2.5, abs=1e-3)

    s6 = report["6_cache_hit_rate_stats"]
    assert s6["llm_cache"]["lookups"] == 5
    assert s6["llm_cache"]["hits"] == 2
    assert s6["llm_cache"]["hit_rate_percent"] == pytest.approx(40.0)
    assert s6["embedding_cache"]["item_lookups"] == 3
    assert s6["embedding_cache"]["item_hits"] == 1


def test_master_native_http_sut_resurface_and_daily_summary(tmp_path: Path) -> None:
    date_dir = tmp_path / "2026-12-01"
    jiuwen_dir = date_dir / "agent_memory__jiuwen_st__020000"
    resurface_dir = date_dir / "resurface__native__021000"
    digest = "deadbeef1234567890"
    _build_native_jiuwen_run(jiuwen_dir, selection_digest=digest)
    _build_native_http_sut_run(resurface_dir, selection_digest=digest)

    generate_report_for_run(jiuwen_dir)
    assert detect_subject_type(resurface_dir) == "competitor"
    res_report, _ = generate_report_for_run(resurface_dir)

    assert res_report["1_test_subject"]["subject_id"] == "resurface"
    assert res_report["1_test_subject"]["subject_type"] == "competitor"
    by_q = {
        row["query_id"]: row for row in res_report["3_question_results_and_accuracy"]["questions"]
    }
    assert by_q["q1"]["retrieved_contexts"][0]["unit_id"] == "rs-rec-1"
    assert by_q["q1"]["retrieved_contexts"][0]["event_ids"] == ["e1"]
    assert by_q["q2"]["retrieved_contexts"][0]["unit_id"] == "rs-rec-2"

    s4 = res_report["4_question_token_usage_by_stage"]["totals_by_stage"]
    assert s4["all_embedding"]["total_tokens"] == 55
    assert s4["all_llm"]["total_tokens"] == 160

    summary, sum_paths = generate_daily_summary(date_dir)
    for key in ("json_path", "markdown_path", "html_path"):
        assert Path(sum_paths[key]).is_file()
    assert len(summary["selection_groups"]) == 1
    assert set(summary["selection_groups"][0]["subject_labels"]) == {
        "Agent Memory (jiuwen-st)",
        "Resurface (resurface)",
    }


def test_master_native_http_sut_audit_status_and_mnemotree_starwing(tmp_path: Path) -> None:
    date_dir = tmp_path / "2026-12-01"
    digest = "deadbeef1234567890"
    for kind, expected_name in (("mnemotree", "mnemotree"), ("starwing", "Starwing")):
        run_dir = date_dir / f"{kind}__native__030000"
        _build_native_http_sut_run(run_dir, selection_digest=digest, kind=kind, name=expected_name)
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
                    "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
                    "elapsed_ms": 200.0,
                },
            ],
        )
        assert detect_subject_type(run_dir) == "competitor"
        rep, _ = generate_report_for_run(run_dir)
        assert rep["1_test_subject"]["subject_id"] == kind
        assert rep["1_test_subject"]["subject_name"] == expected_name
        emb_cache = rep["6_cache_hit_rate_stats"]["embedding_cache"]
        assert emb_cache["item_lookups"] == 3
        assert emb_cache["item_hits"] == 1
        assert emb_cache["item_misses"] == 2
        emb_stage = rep["4_question_token_usage_by_stage"]["totals_by_stage"]["all_embedding"]
        assert emb_stage["total_tokens"] == 75
        assert emb_stage.get("error_calls", 0) == 0

    summary, sum_paths = generate_daily_summary(date_dir)
    for key in ("json_path", "markdown_path", "html_path"):
        assert Path(sum_paths[key]).is_file()
    assert len(summary["selection_groups"]) == 1
