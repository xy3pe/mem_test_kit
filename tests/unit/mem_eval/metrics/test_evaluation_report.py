"""Unit tests for canonical multi-dataset evaluation report builder and renderer."""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from mem_eval.common.contracts.benchmark import TaskFamily
from mem_eval.common.contracts.specs import ContractError
from mem_eval.metrics.evaluation_report import (
    QueryEvaluation,
    build_evaluation_report,
    render_evaluation_markdown,
    write_evaluation_report,
)


def _evaluation(
    query_id: str,
    source_id: str,
    *,
    status: str = "succeeded",
    judge_score: float = 1.0,
    judge_passed: bool | None = True,
    primary_metric_name: str = "judge_pass_rate",
    primary_metric_value: float = 1.0,
) -> QueryEvaluation:
    return QueryEvaluation(
        query_id=query_id,
        source_id=source_id,
        history_id=f"history-{query_id}",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single",
        protocol_id="open_qa.v1",
        context_profile_id="full",
        feature_arm="baseline",
        top_k=10,
        status=status,
        ranked_event_ids=("noise", "answer"),
        relevant_event_ids=("answer",),
        returned_session_ids=(("noise-session",), ("answer-session",)),
        gold_session_ids=("answer-session",),
        answer_score=0.5,
        judge_score=judge_score,
        judge_passed=judge_passed,
        primary_metric_name=primary_metric_name,
        primary_metric_value=primary_metric_value,
        usage_observed=True,
        cache_status="hit" if source_id == "source-a" else "miss",
        prompt_tokens=10,
        completion_tokens=5,
        upstream_requests=0 if source_id == "source-a" else 1,
        latency_ms=100.0,
        metrics={"custom": 2.0},
    )


def test_cutoff_is_counted_in_ranked_items() -> None:
    case = _evaluation("q", "source-a")
    at_10 = replace(
        case,
        ranked_event_ids=("noise",),
        returned_session_ids=(),
        events_by_item=(("noise",),) + ((),) * 9,
        sessions_by_item=(("noise-session",),) + ((),) * 9,
    )
    at_20 = replace(
        at_10,
        top_k=20,
        ranked_event_ids=("noise", "answer"),
        events_by_item=(*at_10.events_by_item, ("answer",)),
        sessions_by_item=(*at_10.sessions_by_item, ("answer-session",)),
    )
    report = build_evaluation_report([at_10, at_20])
    assert report["query_count"] == 1
    assert report["query_cutoff_count"] == 2
    at_10_metrics = report["source_cutoffs"][0]["metrics"]
    assert at_10_metrics["event_metrics"]["recall@10"] == 0
    assert at_10_metrics["event_metrics"]["precision@10"] == 0
    assert "recall@20" not in at_10_metrics["event_metrics"]
    metrics = report["source_cutoffs"][1]["metrics"]
    assert metrics["event_metrics"]["recall@20"] == 1
    assert metrics["event_metrics"]["precision@20"] == 0.05
    assert metrics["session_metrics"]["session_recall@20"] == 1
    assert "recall@10" not in metrics["event_metrics"]


def test_cache_hit_cannot_report_upstream_request() -> None:
    with pytest.raises(ContractError):
        QueryEvaluation(
            query_id="q",
            source_id="source",
            history_id="history",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single",
            protocol_id="open_qa.v1",
            context_profile_id="full",
            feature_arm="baseline",
            top_k=10,
            cache_status="hit",
            upstream_requests=1,
        )


def test_sources_and_statuses_are_not_mixed() -> None:
    report = build_evaluation_report(
        (
            _evaluation("q-a", "source-a"),
            _evaluation(
                "q-b",
                "source-b",
                judge_score=0.0,
                judge_passed=False,
                primary_metric_value=0.0,
            ),
            _evaluation("q-excluded", "source-b", status="excluded"),
        ),
        campaign={"campaign_id": "campaign-1"},
    )
    assert report["source_ids"] == ["source-a", "source-b"]
    assert report["schema_version"] == 3
    assert report["status_counts"] == {"excluded": 1, "succeeded": 2}
    by_source = {group["source_id"]: group for group in report["groups"]}
    source_a = by_source["source-a"]["metrics"]
    source_b = by_source["source-b"]["metrics"]
    assert source_a["event_metrics"]["recall@10"] == 1.0
    assert source_a["event_metrics"]["precision@10"] == 0.1
    assert source_a["session_metrics"]["session_enrichment@10"] == 0.5
    assert source_a["cache"]["hit_rate"] == 1.0
    assert source_b["cache"]["upstream_requests"] == 2
    assert source_a["judge"]["pass_count"] == 1
    assert source_b["judge"]["pass_count"] == 0


def test_source_summary_keeps_mixed_primary_metrics_separate() -> None:
    rubric = replace(
        _evaluation("q-rubric", "beam"),
        canonical_family=TaskFamily.CONTRADICTION_RESOLUTION,
        primary_metric_name="beam_rubric_mean",
        primary_metric_value=0.8,
    )
    ordering = replace(
        _evaluation("q-ordering", "beam"),
        canonical_family=TaskFamily.SUMMARIZATION,
        primary_metric_name="beam_event_ordering_tau_norm",
        primary_metric_value=0.25,
    )
    report = build_evaluation_report((rubric, ordering))
    source_metrics = report["source_cutoffs"][0]["metrics"]
    assert source_metrics["primary_score"]["name"] == "multiple"
    assert source_metrics["primary_score"]["value"] is None
    assert len(source_metrics["primary_scores"]) == 2


def test_retrieval_qa_and_cost_use_independent_masks() -> None:
    failed_qa = replace(
        _evaluation("q-partial", "source-a", judge_passed=False, primary_metric_value=0.0),
        status="failed",
        retrieval_status="succeeded",
        qa_status="failed",
        usage_observed=True,
        cache_status="miss",
        prompt_tokens=100,
        completion_tokens=20,
        upstream_requests=2,
    )
    report = build_evaluation_report((failed_qa,))
    metrics = report["groups"][0]["metrics"]
    assert metrics["retrieval_query_count"] == 1
    assert metrics["qa_query_count"] == 0
    assert metrics["event_metrics"]["recall@10"] == 1.0
    assert metrics["usage"]["prompt_tokens"] == 100
    assert metrics["cache"]["upstream_requests"] == 2


def test_unavailable_provenance_is_not_scored_as_zero_recall() -> None:
    report = build_evaluation_report(
        (replace(_evaluation("q-unmapped", "source-a"), provenance_status="unavailable"),)
    )
    metrics = report["groups"][0]["metrics"]
    assert metrics["graded_retrieval_count"] == 0
    assert metrics["unavailable_provenance_count"] == 1
    assert metrics["event_metrics"]["recall@10"] is None


def test_fractional_beam_scores_and_report_writer(tmp_path: Path) -> None:
    report = build_evaluation_report(
        (
            _evaluation(
                "q-rubric",
                "beam",
                judge_score=0.75,
                judge_passed=None,
                primary_metric_name="beam_rubric_mean",
                primary_metric_value=0.75,
            ),
        )
    )
    markdown = render_evaluation_markdown(report)
    assert "beam_rubric_mean" in markdown
    assert "QA pass" not in markdown

    written = write_evaluation_report(report, tmp_path)
    for key in ("json_path", "markdown_path"):
        assert stat.S_IMODE(Path(written[key]).stat().st_mode) == 0o644
    assert json.loads(Path(written["json_path"]).read_text(encoding="utf-8"))["query_count"] == 1
    assert "Canonical Memory Evaluation Report" in Path(written["markdown_path"]).read_text(
        encoding="utf-8"
    )
    assert len(written["json_sha256"]) == 64
    assert len(written["markdown_sha256"]) == 64


def test_wall_and_upstream_latency_split_excludes_cache_hits() -> None:
    with pytest.raises(ContractError):
        QueryEvaluation(
            query_id="bad-hit",
            source_id="longmemeval",
            history_id="h1",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single-session-user",
            protocol_id="longmemeval_default",
            context_profile_id="longmemeval_s",
            feature_arm="baseline",
            top_k=50,
            cache_status="hit",
            latency_ms=2.0,
            upstream_latency_ms=2.0,
        )

    evaluations = [
        QueryEvaluation(
            query_id="q-hit",
            source_id="longmemeval",
            history_id="h1",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single-session-user",
            protocol_id="longmemeval_default",
            context_profile_id="longmemeval_s",
            feature_arm="baseline",
            top_k=50,
            primary_metric_name="semantic_accuracy",
            primary_metric_value=1.0,
            cache_status="hit",
            latency_ms=2.0,
        ),
        QueryEvaluation(
            query_id="q-miss-1",
            source_id="longmemeval",
            history_id="h1",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single-session-user",
            protocol_id="longmemeval_default",
            context_profile_id="longmemeval_s",
            feature_arm="baseline",
            top_k=50,
            primary_metric_name="semantic_accuracy",
            primary_metric_value=1.0,
            cache_status="miss",
            upstream_requests=1,
            latency_ms=100.0,
            upstream_latency_ms=100.0,
        ),
        QueryEvaluation(
            query_id="q-bypass-2",
            source_id="longmemeval",
            history_id="h1",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single-session-user",
            protocol_id="longmemeval_default",
            context_profile_id="longmemeval_s",
            feature_arm="baseline",
            top_k=50,
            primary_metric_name="semantic_accuracy",
            primary_metric_value=0.0,
            cache_status="bypass",
            upstream_requests=1,
            latency_ms=300.0,
            upstream_latency_ms=300.0,
        ),
        QueryEvaluation(
            query_id="q-partial-hit",
            source_id="longmemeval",
            history_id="h1",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single-session-user",
            protocol_id="longmemeval_default",
            context_profile_id="longmemeval_s",
            feature_arm="baseline",
            top_k=50,
            primary_metric_name="semantic_accuracy",
            primary_metric_value=1.0,
            cache_status="unknown",
            upstream_requests=1,
            latency_ms=80.0,
            upstream_latency_ms=None,
        ),
    ]
    report = build_evaluation_report(evaluations)
    metrics = report["groups"][0]["metrics"]
    assert metrics["wall_latency_ms"]["count"] == 4
    assert metrics["wall_latency_ms"]["p50"] == 90.0
    assert metrics["upstream_sample_count"] == 2
    assert metrics["upstream_latency_ms"]["p50"] == 200.0
    assert metrics["cache_hit_rate"] == pytest.approx(0.25)
