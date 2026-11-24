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
        metrics = report["source_cutoffs"][1]["metrics"]
        self.assertEqual(metrics["event_metrics"]["recall@10"], 0)
        self.assertEqual(metrics["event_metrics"]["recall@20"], 1)
        self.assertEqual(metrics["session_metrics"]["session_recall@10"], 0)
        self.assertEqual(metrics["session_metrics"]["session_recall@20"], 1)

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
        self.assertEqual(report["schema_version"], 2)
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
        self.assertEqual(source_a["event_metrics"]["recall@1"], 0.0)
        self.assertEqual(source_a["event_metrics"]["recall@5"], 1.0)
        self.assertEqual(
            source_a["session_metrics"]["session_recall@5"],
            1.0,
        )
        self.assertEqual(
            source_a["session_metrics"]["session_enrichment@5"],
            0.5,
        )
        self.assertEqual(source_a["cache"]["hit_rate"], 1.0)
        self.assertEqual(source_b["cache"]["hit_rate"], 0.0)
        self.assertEqual(source_a["cache"]["upstream_requests"], 0)
        self.assertEqual(source_b["cache"]["upstream_requests"], 1)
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


if __name__ == "__main__":
    unittest.main()
