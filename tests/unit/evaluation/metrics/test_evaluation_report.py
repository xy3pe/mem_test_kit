import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from template.evaluation.contracts.benchmark import TaskFamily
from template.evaluation.contracts.specs import ContractError
from template.evaluation.metrics.evaluation_report import (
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


class EvaluationReportTests(unittest.TestCase):
    def test_cutoff_is_counted_in_ranked_items(self) -> None:
        case = _evaluation("q", "source-a")
        at_10 = replace(
            case, ranked_event_ids=("noise",),
            returned_session_ids=(),
            events_by_item=(("noise",),) + ((),) * 9,
            sessions_by_item=(("noise-session",),) + ((),) * 9,
        )
        at_20 = replace(
            at_10, top_k=20, ranked_event_ids=("noise", "answer"),
            events_by_item=(*at_10.events_by_item, ("answer",)),
            sessions_by_item=(*at_10.sessions_by_item, ("answer-session",)),
        )
        report = build_evaluation_report([at_10, at_20])
        self.assertEqual(report["query_count"], 1)
        self.assertEqual(report["query_cutoff_count"], 2)
        at_10_metrics = report["source_cutoffs"][0]["metrics"]
        self.assertEqual(at_10_metrics["event_metrics"]["recall@10"], 0)
        self.assertEqual(at_10_metrics["event_metrics"]["precision@10"], 0)
        self.assertNotIn("recall@20", at_10_metrics["event_metrics"])
        metrics = report["source_cutoffs"][1]["metrics"]
        self.assertEqual(metrics["event_metrics"]["recall@20"], 1)
        self.assertEqual(metrics["event_metrics"]["precision@20"], 0.05)
        self.assertEqual(metrics["session_metrics"]["session_recall@20"], 1)
        self.assertNotIn("recall@10", metrics["event_metrics"])

    def test_cache_hit_cannot_report_upstream_request(self) -> None:
        with self.assertRaises(ContractError):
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

    def test_sources_and_statuses_are_not_mixed(self) -> None:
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

        self.assertEqual(report["source_ids"], ["source-a", "source-b"])
        self.assertEqual(report["schema_version"], 3)
        self.assertEqual(
            report["status_counts"],
            {"excluded": 1, "succeeded": 2},
        )
        self.assertEqual(len(report["groups"]), 2)
        by_source = {group["source_id"]: group for group in report["groups"]}
        source_a = by_source["source-a"]["metrics"]
        source_b = by_source["source-b"]["metrics"]
        self.assertEqual(source_a["formal_query_count"], 1)
        self.assertEqual(source_b["formal_query_count"], 1)
        self.assertEqual(source_a["event_metrics"]["recall@10"], 1.0)
        self.assertEqual(source_a["event_metrics"]["precision@10"], 0.1)
        self.assertEqual(source_a["event_metrics"]["hit@10"], 1.0)
        self.assertEqual(
            source_a["session_metrics"]["session_recall@10"],
            1.0,
        )
        self.assertEqual(
            source_a["session_metrics"]["session_enrichment@10"],
            0.5,
        )
        self.assertEqual(source_a["cache"]["hit_rate"], 1.0)
        self.assertEqual(source_b["cache"]["hit_rate"], 0.0)
        self.assertEqual(source_a["cache"]["upstream_requests"], 0)
        self.assertEqual(source_b["cache"]["upstream_requests"], 2)
        self.assertEqual(source_a["primary_score"]["name"], "judge_pass_rate")
        self.assertEqual(source_a["primary_score"]["value"], 1.0)
        self.assertEqual(
            source_b["status_counts"],
            {"excluded": 1, "succeeded": 1},
        )
        self.assertEqual(source_a["judge"]["pass_rate"], 1.0)
        self.assertEqual(source_a["judge"]["pass_count"], 1)
        self.assertEqual(source_b["judge"]["pass_rate"], 0.0)
        self.assertEqual(source_b["judge"]["pass_count"], 0)

    def test_source_summary_keeps_mixed_primary_metrics_separate(self) -> None:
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

        self.assertEqual(source_metrics["primary_score"]["name"], "multiple")
        self.assertIsNone(source_metrics["primary_score"]["value"])
        self.assertEqual(
            source_metrics["primary_scores"],
            [
                {
                    "name": "beam_event_ordering_tau_norm",
                    "value": 0.25,
                    "count": 1,
                    "aggregation": "mean",
                },
                {
                    "name": "beam_rubric_mean",
                    "value": 0.8,
                    "count": 1,
                    "aggregation": "mean",
                },
            ],
        )

    def test_retrieval_qa_and_cost_use_independent_masks(self) -> None:
        failed_qa = replace(
            _evaluation(
                "q-partial",
                "source-a",
                judge_passed=False,
                primary_metric_value=0.0,
            ),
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
        self.assertEqual(metrics["retrieval_query_count"], 1)
        self.assertEqual(metrics["qa_query_count"], 0)
        self.assertEqual(metrics["event_metrics"]["recall@10"], 1.0)
        self.assertEqual(metrics["usage"]["prompt_tokens"], 100)
        self.assertEqual(metrics["cache"]["upstream_requests"], 2)

    def test_unavailable_provenance_is_not_scored_as_zero_recall(self) -> None:
        report = build_evaluation_report(
            (
                replace(
                    _evaluation("q-unmapped", "source-a"),
                    provenance_status="unavailable",
                ),
            )
        )
        metrics = report["groups"][0]["metrics"]
        self.assertEqual(metrics["retrieval_query_count"], 1)
        self.assertEqual(metrics["graded_retrieval_count"], 0)
        self.assertEqual(metrics["unavailable_provenance_count"], 1)
        self.assertIsNone(metrics["event_metrics"]["recall@10"])
        self.assertEqual(metrics["qa_query_count"], 1)

    def test_fractional_beam_scores_are_not_thresholded(self) -> None:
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
        primary = report["groups"][0]["metrics"]["primary_score"]
        self.assertEqual(primary["name"], "beam_rubric_mean")
        self.assertEqual(primary["value"], 0.75)
        markdown = render_evaluation_markdown(report)
        self.assertIn("beam_rubric_mean", markdown)
        self.assertNotIn("QA pass", markdown)

    def test_event_ordering_uses_tau_norm_primary_metric(self) -> None:
        report = build_evaluation_report(
            (
                _evaluation(
                    "q-order",
                    "beam",
                    judge_score=0.625,
                    judge_passed=None,
                    primary_metric_name="beam_event_ordering_tau_norm",
                    primary_metric_value=0.625,
                ),
            )
        )
        primary = report["groups"][0]["metrics"]["primary_score"]
        self.assertEqual(primary["name"], "beam_event_ordering_tau_norm")
        self.assertEqual(primary["value"], 0.625)

    def test_report_writer_emits_json_and_markdown(self) -> None:

        report = build_evaluation_report((_evaluation("q-a", "source-a"),))
        with tempfile.TemporaryDirectory() as directory:
            written = write_evaluation_report(report, directory)
            json_path = Path(written["json_path"])
            markdown_path = Path(written["markdown_path"])

            self.assertEqual(
                json.loads(json_path.read_text(encoding="utf-8"))["query_count"],
                1,
            )
            self.assertIn(
                "Canonical Memory Evaluation Report",
                markdown_path.read_text(encoding="utf-8"),
            )
            self.assertEqual(len(written["json_sha256"]), 64)
            self.assertEqual(len(written["markdown_sha256"]), 64)

    def test_wall_and_upstream_latency_split_excludes_cache_hits(self) -> None:
        with self.assertRaises(ContractError):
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
        self.assertEqual(metrics["wall_latency_ms"]["count"], 4)
        self.assertEqual(metrics["wall_latency_ms"]["p50"], 90.0)
        self.assertEqual(metrics["latency_ms"], metrics["wall_latency_ms"])
        # Partial-hit query (upstream_latency_ms=None) must NOT silently fall back to wall latency_ms.
        self.assertEqual(metrics["upstream_sample_count"], 2)
        self.assertEqual(metrics["upstream_latency_ms"]["count"], 2)
        self.assertEqual(metrics["upstream_latency_ms"]["p50"], 200.0)
        self.assertAlmostEqual(metrics["cache_hit_rate"], 1.0 / 4.0)
        self.assertAlmostEqual(metrics["cache"]["hit_rate"], 1.0 / 4.0)


if __name__ == "__main__":
    unittest.main()
