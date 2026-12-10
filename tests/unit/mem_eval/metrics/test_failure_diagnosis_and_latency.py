"""Unit tests for deterministic failure diagnosis, latency stats, and daily metrics helpers."""

from __future__ import annotations

import pytest

from mem_eval.metrics.daily_metrics import (
    percentile_distribution,
    public_error,
    render_html_table,
)
from mem_eval.metrics.failure_diagnosis import (
    diagnose_question,
    extract_gold_events,
    extract_history_build_index,
    is_failed_or_imperfect,
    normalize_agent_memory_contexts,
    normalize_competitor_contexts,
    summarize_failure_diagnoses,
)
from mem_eval.metrics.latency_stats import (
    classify_write_history,
    compute_distribution,
    evaluate_latency_gate,
    history_length_bucket,
)


def test_all_failure_taxonomy_categories_are_classified_deterministically() -> None:
    history_doc = {
        "source_id": "locomo_refined",
        "history": {
            "history_id": "h1",
            "events": [
                {
                    "event_id": "D1:1",
                    "session_id": "D1",
                    "timestamp": "2022-10-05T14:00:00",
                    "speaker": "Joanna",
                    "text": "I baked a chocolate raspberry tart today!",
                },
                {
                    "event_id": "D2:1",
                    "session_id": "D2",
                    "timestamp": "2022-10-10T10:00:00",
                    "speaker": "Joanna",
                    "text": "I always keep my stuffed dog Tilly with me while writing.",
                },
                {
                    "event_id": "D3:1",
                    "session_id": "D3",
                    "timestamp": "2022-10-12T10:00:00",
                    "speaker": "Joanna",
                    "text": "My sister Clara lives in Lisbon.",
                },
            ],
        },
    }
    build_doc = {
        "history_id": "h1",
        "key2ids": {"D1:1": ["u1"], "D2:1": ["u2"]},
        "persisted_units": [
            {
                "id": "u1",
                "segments": [{"content": "[Joanna]: I baked a chocolate raspberry tart today!"}],
                "temporal": {"t_message": "2022-10-05T14:00:00"},
                "system_metadata": {"speaker": "Joanna", "session_id": "D1"},
            },
            {
                "id": "u2",
                "segments": [
                    {
                        "content": (
                            "[Joanna]: I always keep my stuffed dog Tilly with me while writing."
                        )
                    }
                ],
                "temporal": {"t_message": "2022-10-10T10:00:00"},
                "system_metadata": {"speaker": "Joanna", "session_id": "D2"},
            },
        ],
    }
    hb_idx = extract_history_build_index(build_doc)
    gold_d1 = extract_gold_events(history_doc, ("D1:1",), ())
    ctxs_d1 = normalize_agent_memory_contexts(
        [
            {
                "unit_id": "u1",
                "score": 0.9,
                "content": "[Joanna]: I baked a chocolate raspberry tart today!",
            }
        ],
        events_by_item=[["D1:1"]],
        sessions_by_item=[["D1"]],
        units_by_id=hb_idx["units_by_id"],
    )

    ev1, diag1, compact1 = diagnose_question(
        status="succeeded",
        passed=False,
        score=0.0,
        error=None,
        top_k=50,
        canonical_family="temporal_reasoning",
        raw_family="temporal",
        question="When did Joanna bake a chocolate raspberry tart?",
        reference_answers=("5 October, 2022",),
        model_answer="Not enough date info to determine.",
        gold_events=gold_d1,
        retrieved_contexts=ctxs_d1,
        history_build_index=hb_idx,
    )
    assert diag1["code"] == "metadata_loss"
    assert ev1["first_gold_rank"] == 1
    assert ev1["gold_content_has_date"] is False
    assert compact1[0]["is_gold"] is True
    assert compact1[0]["timestamp"] == "2022-10-05T14:00:00"

    gold_d2 = extract_gold_events(history_doc, ("D2:1",), ())
    ev2, diag2, _ = diagnose_question(
        status="succeeded",
        passed=False,
        score=0.0,
        error=None,
        top_k=50,
        canonical_family="single_fact_recall",
        raw_family="single",
        question="What does Joanna keep with her while writing?",
        reference_answers=("stuffed dog Tilly",),
        model_answer="Her journal.",
        gold_events=gold_d2,
        retrieved_contexts=ctxs_d1,
        history_build_index=hb_idx,
    )
    assert diag2["code"] == "retrieval_miss"
    assert ev2["persisted_hits"] == 1

    gold_d3 = extract_gold_events(history_doc, ("D3:1",), ())
    ev3, diag3, _ = diagnose_question(
        status="succeeded",
        passed=False,
        score=0.0,
        error=None,
        top_k=50,
        canonical_family="single_fact_recall",
        raw_family="single",
        question="Where does Clara live?",
        reference_answers=("Lisbon",),
        model_answer="Unknown.",
        gold_events=gold_d3,
        retrieved_contexts=ctxs_d1,
        history_build_index=hb_idx,
    )
    assert diag3["code"] == "extraction_loss"
    assert ev3["persisted_hits"] == 0

    gold_both = extract_gold_events(history_doc, ("D1:1", "D2:1"), ())
    ev4, diag4, _ = diagnose_question(
        status="succeeded",
        passed=False,
        score=0.0,
        error=None,
        top_k=50,
        canonical_family="multi_fact_synthesis",
        raw_family="multi",
        question="Combine tart and Tilly.",
        reference_answers=("tart and Tilly",),
        model_answer="Only tart.",
        gold_events=gold_both,
        retrieved_contexts=ctxs_d1,
        history_build_index=hb_idx,
    )
    assert diag4["code"] == "partial_retrieval"
    assert ev4["evidence_recall_at_k"] == pytest.approx(0.5)

    comp_ctxs = normalize_competitor_contexts(
        [
            {
                "id": "hit-1",
                "score": 0.42,
                "created_at": "2022-10-05T14:00:00+00:00",
                "content": (
                    "[2022-10-05 14:00] user: [Joanna]: I baked a chocolate raspberry tart today!"
                ),
            }
        ]
    )
    ev5, diag5, _ = diagnose_question(
        status="succeeded",
        passed=False,
        score=0.0,
        error=None,
        top_k=50,
        canonical_family="temporal_reasoning",
        raw_family="temporal",
        question="When did Joanna bake a chocolate raspberry tart?",
        reference_answers=("5 October, 2022",),
        model_answer="November 2022.",
        gold_events=gold_d1,
        retrieved_contexts=comp_ctxs,
    )
    assert diag5["code"] == "answer_reasoning_error"
    assert ev5["gold_content_has_date"] is True

    _, diag6, _ = diagnose_question(
        status="succeeded",
        passed=False,
        score=0.0,
        error=None,
        top_k=50,
        canonical_family="temporal_reasoning",
        raw_family="temporal",
        question="When did Joanna bake a chocolate raspberry tart?",
        reference_answers=("5 October, 2022",),
        model_answer="She made it on 5 October, 2022.",
        gold_events=gold_d1,
        retrieved_contexts=comp_ctxs,
    )
    assert diag6["code"] == "judge_error_suspect"

    _, diag7, _ = diagnose_question(
        status="failed",
        passed=None,
        score=None,
        error="TimeoutError: exceeded 120s",
        top_k=50,
        canonical_family="single_fact_recall",
        raw_family="single",
        question="Test?",
        reference_answers=("yes",),
        model_answer="",
        gold_events=gold_d1,
        retrieved_contexts=(),
    )
    assert diag7["code"] == "runtime_error"

    summary = summarize_failure_diagnoses(
        [
            {
                "query_id": "q1",
                "top_k": 50,
                "is_primary_cutoff": True,
                "diagnosis": diag1,
                "evidence_check": ev1,
            },
            {
                "query_id": "q2",
                "top_k": 50,
                "is_primary_cutoff": True,
                "diagnosis": diag2,
                "evidence_check": ev2,
            },
        ],
        primary_cutoff=50,
    )
    assert summary["failed_or_imperfect_count"] == 2
    assert summary["evidence_recall_at_k_percent"] == 50.0
    assert is_failed_or_imperfect(status="succeeded", passed=None, score=0.5) is True
    assert is_failed_or_imperfect(status="succeeded", passed=True, score=1.0) is False


def test_latency_distribution_write_classification_and_gates() -> None:
    dist = compute_distribution([10.0, 20.0, 30.0, 40.0, 100.0, float("nan"), True, None], digits=2)
    assert dist["count"] == 5
    assert dist["p50"] == 30.0
    assert dist["p99"] >= dist["p95"] >= dist["p90"]
    assert compute_distribution([float("inf"), False])["count"] == 0

    sync_prof = classify_write_history(
        history_wall_ms=1520.0,
        turn_ack_ms=[600.0, 450.0, 450.0],
        event_count=3,
        write_granularity="turn",
    )
    assert sync_prof["write_mode"] == "sync"
    assert sync_prof["effective_turn_ms"] == pytest.approx(1520.0 / 3.0, abs=0.01)

    async_prof = classify_write_history(
        history_wall_ms=12060.0,
        turn_ack_ms=[20.0, 20.0, 20.0],
        turn_ready_ms=[4000.0, 3900.0, 4100.0],
        deferred_build_wall_ms=3000.0,
        has_queued_state=True,
        event_count=3,
        write_granularity="turn",
    )
    assert async_prof["write_mode"] == "async"
    assert async_prof["async_drain_ms"] == 12000.0
    assert history_length_bucket(20)[0] == "short_lt50"
    assert history_length_bucket(120)[0] == "medium_50_199"
    assert history_length_bucket(300)[0] == "long_ge200"

    low_n = evaluate_latency_gate(
        rule_name="max_retrieval_p95_increase_pct",
        label="检索 P95",
        base_ms=200.0,
        head_ms=600.0,
        sample_count=10,
        max_increase_pct=25.0,
    )
    assert low_n["triggered"] is False
    assert "insufficient_samples" in low_n["skipped_reason"]

    tiny_delta = evaluate_latency_gate(
        rule_name="max_retrieval_p95_increase_pct",
        label="检索 P95",
        base_ms=10.0,
        head_ms=15.0,
        sample_count=50,
        max_increase_pct=25.0,
    )
    assert tiny_delta["triggered"] is False

    real_reg = evaluate_latency_gate(
        rule_name="max_retrieval_p95_increase_pct",
        label="检索 P95",
        base_ms=200.0,
        head_ms=400.0,
        sample_count=50,
        max_increase_pct=25.0,
    )
    assert real_reg["triggered"] is True
    assert "+100.00%" in real_reg["message"]


def test_daily_metrics_pure_helpers() -> None:
    dist = percentile_distribution([10.0, 20.0, 30.0])
    assert dist["n"] == 3
    assert dist["p50"] == 20.0
    assert "sk-secret12345678" not in public_error("bad key sk-secret12345678")
    html = render_html_table(["A", "B"], [[1, 2.5], [None, "<x>"]])
    assert "<th>A</th>" in html
    assert "&lt;x&gt;" in html
