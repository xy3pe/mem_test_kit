"""Unit tests for Phase 47: paired daily diff, regression gate boundaries, and hardened trend HTML."""

from __future__ import annotations

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_diff import (  # noqa: E402
    build_regression_webhook_payload,
    diff_runs,
    render_daily_diff_markdown,
    write_daily_diff,
)
from daily_trend_html import render_daily_trend_html  # noqa: E402


def _make_report_doc(
    *,
    run_date: str,
    commit: str,
    questions: list[dict],
    primary_cutoff: int = 50,
    planned: int | None = None,
    completion_reason: str = "",
    config_group: str = "baseline_top50",
) -> dict:
    succeeded = [q for q in questions if q.get("status") == "succeeded"]
    mean_score = (
        round(
            sum(float(q.get("score") or 0.0) for q in succeeded) * 100.0 / len(succeeded),
            2,
        )
        if succeeded
        else 0.0
    )
    subject = {
        "subject_id": "agent_memory",
        "subject_name": "Agent Memory",
        "subject_type": "agent_memory",
        "commit": commit,
        "run_date": run_date,
        "total_wall_seconds": 120.5,
        "selection": {"selection_key": "daily-422"},
    }
    if completion_reason:
        subject["completion_reason"] = completion_reason
    return {
        "schema_version": 1,
        "generated_at": f"{run_date}T08:00:00+08:00",
        "1_test_subject": subject,
        "2_config_group": {
            "config_group": config_group,
            "primary_cutoff": primary_cutoff,
            "cutoffs": [primary_cutoff],
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": primary_cutoff,
            "overall_accuracy": {
                "planned_questions": planned if planned is not None else len(questions),
                "succeeded_questions": len(succeeded),
                "overall_mean_score_percent": mean_score,
                "binary_accuracy_percent": mean_score,
            },
            "questions": questions,
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "all_llm": {"total_tokens": 10000},
                "all_embedding": {"total_tokens": 2000},
            }
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {"hit_rate_percent": 50.0},
            "embedding_cache": {"item_hit_rate_percent": 90.0},
        },
    }


def _make_q(
    source_id: str,
    query_id: str,
    *,
    score: float,
    passed: bool,
    diag_code: str,
    status: str = "succeeded",
    family: str = "single_fact_recall",
    top_k: int = 50,
    use_legacy_cutoff_key: bool = False,
) -> dict:
    row = {
        "source_id": source_id,
        "query_id": query_id,
        "status": status,
        "score": score,
        "passed": passed,
        "canonical_family": family,
        "question": f"Question {query_id}?",
        "reference_answers": ["gold answer"],
        "model_answer": "model answer",
        "diagnosis": {"code": diag_code, "label": diag_code},
        "evidence_check": {"gold_total": 1, "retrieved_hits": 1 if passed else 0},
    }
    if use_legacy_cutoff_key:
        row["cutoff"] = top_k
    else:
        row["top_k"] = top_k
    return row


class DailyDiffTests(unittest.TestCase):
    def test_paired_intersection_isolates_timeboxed_unpaired_and_triggers_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "2026-12-01" / "agent_memory__baseline_top50"
            head_dir = root / "2026-12-02" / "agent_memory__feature_top50"
            base_dir.mkdir(parents=True)
            head_dir.mkdir(parents=True)

            base_doc = _make_report_doc(
                run_date="2026-12-01",
                commit="aaaa1111bbbb",
                questions=[
                    _make_q("halumem", "q1|pipe\nline", score=1.0, passed=True, diag_code="passed"),
                    _make_q("perltqa_zh", "q2", score=1.0, passed=True, diag_code="passed"),
                    _make_q(
                        "longmemeval",
                        "q3",
                        score=0.0,
                        passed=False,
                        diag_code="answer_reasoning_error",
                        family="temporal_reasoning",
                    ),
                    _make_q("beam", "q4", score=0.0, passed=False, diag_code="retrieval_miss"),
                ],
                planned=4,
            )
            # Head was time-boxed (3/4 succeeded) and uses a different config_group (A/B diff)
            head_doc = _make_report_doc(
                run_date="2026-12-02",
                commit="cccc2222dddd",
                config_group="feature_top50",
                questions=[
                    _make_q("halumem", "q1|pipe\nline", score=0.0, passed=False, diag_code="retrieval_miss"),
                    _make_q("perltqa_zh", "q2", score=0.0, passed=False, diag_code="extraction_loss"),
                    _make_q(
                        "longmemeval",
                        "q3",
                        score=1.0,
                        passed=True,
                        diag_code="passed",
                        family="temporal_reasoning",
                    ),
                ],
                planned=4,
                completion_reason="time_boxed",
            )
            (base_dir / "daily_eval_report.json").write_text(
                json.dumps(base_doc), encoding="utf-8"
            )
            (head_dir / "daily_eval_report.json").write_text(
                json.dumps(head_doc), encoding="utf-8"
            )

            diff_doc = diff_runs(
                base_dir,
                head_dir,
                max_score_drop_pct=2.0,
                max_regressed_count=1,
            )
            summary = diff_doc["paired_summary"]
            self.assertEqual(summary["paired_count"], 3)
            self.assertEqual(summary["unpaired_base_only_count"], 1)
            self.assertEqual(summary["unpaired_head_only_count"], 0)
            self.assertAlmostEqual(summary["base_mean_score_percent"], 66.67, places=2)
            self.assertAlmostEqual(summary["head_mean_score_percent"], 33.33, places=2)
            self.assertAlmostEqual(summary["delta_mean_score_percent"], -33.33, places=1)
            self.assertEqual(summary["regressed_count"], 2)
            self.assertEqual(summary["improved_count"], 1)

            ds_names = {row["source_id"]: row["dataset_name"] for row in diff_doc["by_dataset"]}
            self.assertEqual(ds_names["halumem"], "HaluMem")
            self.assertEqual(ds_names["perltqa_zh"], "PerLTQA (ZH)")

            transitions = {
                (t["from_code"], t["to_code"]): t["count"]
                for t in diff_doc["root_cause_transitions"]
            }
            self.assertEqual(transitions[("passed", "retrieval_miss")], 1)
            self.assertEqual(transitions[("passed", "extraction_loss")], 1)
            self.assertEqual(transitions[("answer_reasoning_error", "passed")], 1)

            gate = diff_doc["regression_gate"]
            self.assertFalse(gate["passed"])
            self.assertTrue(gate["triggered"])
            self.assertGreaterEqual(len(gate["triggered_rules"]), 2)

            webhook = build_regression_webhook_payload(diff_doc)
            self.assertEqual(webhook["event"], "daily_evaluation_regression_alert")
            self.assertEqual(webhook["paired_count"], 3)
            self.assertEqual(len(webhook["top_regressions"]), 2)

            md_text = render_daily_diff_markdown(diff_doc)
            self.assertIn("q1\\|pipe line", md_text)

            out_dir = root / "diff-out"
            paths = write_daily_diff(diff_doc, out_dir)
            for key in ("json_path", "markdown_path", "html_path"):
                p = Path(paths[key])
                self.assertTrue(p.is_file())
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
            html_text = Path(paths["html_path"]).read_text(encoding="utf-8")
            self.assertNotIn("https://cdn", html_text)
            self.assertIn('id="diff-ds"', html_text)
            self.assertIn("HaluMem", html_text)
            self.assertIn("Base 独有 1", html_text)
            self.assertEqual(
                [item["query_id"] for item in diff_doc["unpaired"]["base_only"]],
                ["q4"],
            )

    def test_cutoff_compat_zero_paired_gate_and_threshold_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "base"
            head_dir = root / "head"
            base_dir.mkdir()
            head_dir.mkdir()

            base_doc = _make_report_doc(
                run_date="2026-12-01",
                commit="aaaa",
                questions=[
                    _make_q(
                        "locomo_refined",
                        "q1",
                        score=1.0,
                        passed=True,
                        diag_code="passed",
                        top_k=50,
                        use_legacy_cutoff_key=True,
                    ),
                ],
            )
            head_doc = _make_report_doc(
                run_date="2026-12-02",
                commit="bbbb",
                questions=[
                    _make_q(
                        "locomo_refined",
                        "q1",
                        score=1.0,
                        passed=True,
                        diag_code="passed",
                        top_k=50,
                        use_legacy_cutoff_key=False,
                    ),
                ],
            )
            (base_dir / "daily_eval_report.json").write_text(
                json.dumps(base_doc), encoding="utf-8"
            )
            (head_dir / "daily_eval_report.json").write_text(
                json.dumps(head_doc), encoding="utf-8"
            )

            # Explicit --cutoff 50 matches both legacy `cutoff` and canonical `top_k`
            d_ok = diff_runs(base_dir, head_dir, cutoff=50)
            self.assertEqual(d_ok["paired_summary"]["paired_count"], 1)
            self.assertTrue(d_ok["regression_gate"]["passed"])

            # Non-matching cutoff yields paired_count == 0 -> gate MUST fail closed!
            d_empty = diff_runs(base_dir, head_dir, cutoff=200)
            self.assertEqual(d_empty["paired_summary"]["paired_count"], 0)
            self.assertFalse(d_empty["regression_gate"]["passed"])
            self.assertEqual(
                d_empty["regression_gate"]["triggered_rules"][0]["rule"],
                "no_paired_questions",
            )

            # Invalid thresholds (NaN, negative, bool) fail closed with ValueError
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_score_drop_pct=float("nan"))
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_score_drop_pct=-1.0)
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_regressed_count=-1)
            with self.assertRaises(ValueError):
                diff_runs(base_dir, head_dir, max_root_cause_spike=-2)


class DailyTrendHtmlTests(unittest.TestCase):
    def test_trend_html_xss_escape_nan_sanitization_and_cache_columns(self) -> None:
        trend = {
            "schema_version": 1,
            "generated_at": "2026-12-02T10:00:00+08:00",
            "reports_root": "/tmp/reports",
            "date_count": 2,
            "report_count": 2,
            "primary_report_count": 2,
            "archived_report_count": 0,
            "rows": [
                {
                    "run_date": "2026-12-01",
                    "batch_id": "2026-12-01",
                    "date_dir": "2026-12-01",
                    "run_dir": "2026-12-01/agent_memory__baseline_top50",
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "config_group": "baseline_top50",
                    "commit": "<!--</script><script>alert(1)</script>",
                    "selection_key": "daily-422",
                    "is_complete": True,
                    "is_primary_daily_run": True,
                    "planned_questions": 422,
                    "succeeded_questions": 422,
                    "overall_mean_score_percent": float("nan"),
                    "delta_mean_score_percent": None,
                    "evidence_recall_at_k_percent": 82.0,
                    "failure_diagnosis_counts": {"retrieval_miss": 30},
                    "llm_total_tokens": 500000,
                    "total_wall_seconds": 3600.0,
                    "llm_cache_hit_rate_percent": 80.0,
                    "embedding_cache_hit_rate_percent": 95.0,
                    "report_html": "javascript:alert(1)",
                },
                {
                    "run_date": "2026-12-02",
                    "batch_id": "2026-12-02",
                    "run_dir": "2026-12-02/agent_memory__baseline_top50",
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "config_group": "baseline_top50",
                    "commit": "2222bbbb",
                    "selection_key": "daily-422",
                    "is_complete": True,
                    "is_primary_daily_run": True,
                    "planned_questions": 422,
                    "succeeded_questions": 422,
                    "overall_mean_score_percent": 78.2,
                    "delta_mean_score_percent": 2.7,
                    "evidence_recall_at_k_percent": 85.0,
                    "failure_diagnosis_counts": {"retrieval_miss": 24},
                    "llm_total_tokens": 480000,
                    "total_wall_seconds": 3400.0,
                    "llm_cache_hit_rate_percent": 85.0,
                    "embedding_cache_hit_rate_percent": 99.0,
                    "report_html": "2026-12-02/agent_memory__baseline_top50/daily_eval_report.html",
                },
            ],
            "primary_rows": [],
            "archived_rows": [],
        }
        trend["primary_rows"] = list(trend["rows"])
        html_text = render_daily_trend_html(trend)
        self.assertIn("<svg", html_text)
        self.assertIn("2222bbbb", html_text)
        self.assertIn("LLM / Emb 缓存", html_text)
        self.assertIn("safeRelHref", html_text)
        self.assertIn("noopener,noreferrer", html_text)
        self.assertNotIn("<script src=", html_text)
        self.assertNotIn("https://cdn", html_text)
        # Raw script-breaking tokens and NaN must never appear in embedded JSON
        self.assertNotIn("<!--</script>", html_text)
        self.assertNotIn("<script>alert(1)", html_text)
        self.assertIn("\\u003c!--\\u003c/script\\u003e", html_text)
        self.assertNotIn(":NaN", html_text)


if __name__ == "__main__":
    unittest.main()
