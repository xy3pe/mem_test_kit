"""Unit tests for the daily multi-subject comparison & summary report."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_summary import (
    DAILY_SUMMARY_KIND,
    DAILY_SUMMARY_SCHEMA_VERSION,
    SUMMARY_FILENAMES,
    build_daily_summary,
    generate_daily_summary,
    render_daily_summary_html,
    render_daily_summary_markdown,
)
from daily_summary import (
    main as summary_main,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _make_subject_report(
    *,
    subject_id: str,
    subject_name: str,
    subject_type: str,
    config_group: str,
    run_date: str,
    selection_key: str,
    q_outcomes: list[tuple[str, str, str, float | None, bool | None, str, str]],
    llm_tokens: int,
    embed_tokens: int,
    wall_seconds: float,
    llm_hit_pct: float,
    embed_hit_pct: float,
) -> dict:
    """Create a realistic schema_version=1 daily_eval_report.json payload."""
    succeeded = [q for q in q_outcomes if q[5] == "succeeded"]
    scored = [float(q[3]) for q in succeeded if q[3] is not None]
    binary = [q for q in succeeded if q[4] is not None]
    binary_correct = sum(1 for q in binary if q[4])
    continuous = [q for q in succeeded if q[4] is None and q[3] is not None]

    by_ds: dict[str, list] = {}
    for q in q_outcomes:
        by_ds.setdefault(q[0], []).append(q)
    by_dataset = []
    for src, rows in sorted(by_ds.items()):
        valid = [r for r in rows if r[5] == "succeeded" and r[3] is not None]
        bin_rows = [r for r in valid if r[4] is not None]
        by_dataset.append(
            {
                "source_id": src,
                "dataset_name": src.upper(),
                "metric_name": f"{src}_metric",
                "planned_questions": len(rows),
                "succeeded_questions": len(valid),
                "binary_correct": sum(1 for r in bin_rows if r[4])
                if bin_rows
                else None,
                "binary_total": len(bin_rows),
                "mean_score": round(sum(float(r[3]) for r in valid) / len(valid), 6)
                if valid
                else None,
            }
        )

    mean_score = (sum(scored) / len(scored)) if scored else None
    return {
        "schema_version": 1,
        "report_kind": "daily_subject_evaluation_report",
        "generated_at": f"{run_date}T03:00:00+08:00",
        "1_test_subject": {
            "subject_id": subject_id,
            "subject_name": subject_name,
            "subject_type": subject_type,
            "repository": "https://example.invalid/repo.git",
            "commit": "abcdef123456",
            "kit_commit": "112233445566",
            "run_id": f"daily-{subject_id}-{config_group}-001",
            "run_date": run_date,
            "started_at": f"{run_date}T02:00:00+08:00",
            "finished_at": f"{run_date}T02:10:00+08:00",
            "total_wall_seconds": wall_seconds,
            "selection": {
                "selection_key": selection_key,
                "selection_digest": f"digest-{selection_key}",
                "dataset_count": len(by_ds),
                "history_count": 2,
                "question_count": len(q_outcomes),
                "event_count": 200,
                "datasets": sorted(by_ds),
            },
        },
        "2_config_group": {
            "config_group": config_group,
            "description": f"{subject_name} {config_group}",
            "cutoffs": [50],
            "primary_cutoff": 50,
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": 50,
            "overall_accuracy": {
                "planned_questions": len(q_outcomes),
                "succeeded_questions": len(succeeded),
                "failed_questions": len(q_outcomes) - len(succeeded),
                "blocked_questions": 0,
                "overall_mean_score": round(mean_score, 6)
                if mean_score is not None
                else None,
                "overall_mean_score_percent": round(mean_score * 100.0, 2)
                if mean_score is not None
                else None,
                "binary_correct": binary_correct,
                "binary_total": len(binary),
                "binary_accuracy_percent": round(
                    binary_correct * 100.0 / len(binary), 2
                )
                if binary
                else None,
                "continuous_count": len(continuous),
                "continuous_mean_score": round(
                    sum(float(q[3]) for q in continuous) / len(continuous), 4
                )
                if continuous
                else None,
                "by_dataset": by_dataset,
            },
            "questions": [
                {
                    "index": idx,
                    "source_id": q[0],
                    "dataset_name": q[0].upper(),
                    "query_id": q[1],
                    "history_id": f"h-{q[0]}",
                    "canonical_family": q[2],
                    "raw_family": q[2],
                    "top_k": 50,
                    "is_primary_cutoff": True,
                    "status": q[5],
                    "metric_name": f"{q[0]}_metric",
                    "score": q[3],
                    "passed": q[4],
                    "result_label": q[6],
                    "actual_k": 50,
                    "question": f"Sample question for {q[1]}?",
                }
                for idx, q in enumerate(q_outcomes, start=1)
            ],
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "history_build": {
                    "total_tokens": llm_tokens // 2,
                    "logical_total_tokens": llm_tokens // 2,
                    "embedding_tokens": embed_tokens // 2,
                    "upstream_requests": 10,
                },
                "retrieval": {
                    "total_tokens": 0,
                    "logical_total_tokens": 0,
                    "embedding_tokens": embed_tokens // 2,
                    "upstream_requests": 4,
                },
                "answer": {
                    "total_tokens": llm_tokens // 4,
                    "logical_total_tokens": llm_tokens // 4,
                    "embedding_tokens": 0,
                    "upstream_requests": 4,
                },
                "judge": {
                    "total_tokens": llm_tokens - (llm_tokens // 2) - (llm_tokens // 4),
                    "logical_total_tokens": llm_tokens
                    - (llm_tokens // 2)
                    - (llm_tokens // 4),
                    "embedding_tokens": 0,
                    "upstream_requests": 4,
                },
                "all_llm": {
                    "total_tokens": llm_tokens,
                    "logical_total_tokens": llm_tokens + 500,
                },
                "all_embedding": {"total_tokens": embed_tokens},
            },
        },
        "5_question_duration_by_stage": {
            "summary": {
                "run_wall_seconds": wall_seconds,
                "by_stage_seconds": {
                    "history_build": {
                        "mean": 10.0,
                        "p50": 10.0,
                        "p90": 12.0,
                        "total": 20.0,
                    },
                    "retrieval": {"mean": 0.4, "p50": 0.4, "p90": 0.6, "total": 1.6},
                    "answer": {"mean": 1.5, "p50": 1.4, "p90": 2.0, "total": 6.0},
                    "judge": {"mean": 0.6, "p50": 0.6, "p90": 0.8, "total": 2.4},
                    "query_total": {"mean": 2.5, "p50": 2.4, "p90": 3.2, "total": 10.0},
                },
            }
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {
                "lookups": 100,
                "hits": int(llm_hit_pct),
                "hit_rate_percent": llm_hit_pct,
                "upstream_requests": 100 - int(llm_hit_pct),
                "saved_tokens": 500,
            },
            "embedding_cache": {
                "item_lookups": 200,
                "item_hits": int(embed_hit_pct * 2),
                "item_hit_rate_percent": embed_hit_pct,
                "batch_lookups": 20,
                "fully_cached_batches": 10,
                "batch_full_hit_rate_percent": 50.0,
                "saved_items": int(embed_hit_pct * 2),
            },
        },
    }


class DailySummaryTests(unittest.TestCase):
    def test_task_comparison_uses_selected_order_and_retains_both_runs(self):
        from daily_summary import build_task_comparison
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = []
            for ident, date, score in [("b" * 32, "2026-12-01", 0.0), ("a" * 32, "2026-12-02", 1.0)]:
                folder = root / ident / "run"
                doc = _make_subject_report(
                    subject_id="agent_memory", subject_name="Agent Memory", subject_type="agent_memory",
                    config_group="console", run_date=date, selection_key="selected",
                    q_outcomes=[("sample", "q1", "single_fact_recall", score, bool(score), "succeeded", "answer")],
                    llm_tokens=10, embed_tokens=5, wall_seconds=1, llm_hit_pct=50, embed_hit_pct=0,
                )
                _write_json(folder / "daily_eval_report.json", doc)
                (folder / "daily_eval_report.html").write_text("report")
                inputs.append((ident, "同名 <任务>", folder))
            summary = build_task_comparison(inputs)
            group, = summary["selection_groups"]
            baseline, other = group["1_overview"]
            self.assertEqual([baseline["run_dir"], other["run_dir"]], [i[0] for i in inputs])
            self.assertTrue(baseline["is_baseline"])
            self.assertEqual(other["delta_vs_baseline_percent"], 100)
            self.assertEqual(group["5_question_diffs"]["baseline_loss_count"], 1)
            html = render_daily_summary_html(summary)
            self.assertIn("同名 &lt;任务&gt;", html)
            self.assertNotIn("daily-suite-index.md", html)
            for ident, _, _ in inputs:
                self.assertIn(f"/reports/{ident}/daily_eval_report.html", html)
            doc["1_test_subject"]["selection"]["selection_digest"] = "different"
            _write_json(folder / "daily_eval_report.json", doc)
            self.assertEqual(build_task_comparison(inputs)["selection_group_count"], 2)
            with self.assertRaises(ValueError):
                build_task_comparison(inputs[:1] * 2)
            _write_json(folder / "daily_eval_report.json", {})
            with self.assertRaises(ValueError):
                build_task_comparison(inputs)

    def test_multi_subject_summary_groups_selection_keys_and_highlights_diffs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            # Previous day complete baseline (50.0%) and incomplete run (99.0% -> ignored)
            prev_day = reports_root / "2026-11-29"
            _write_json(
                prev_day / "agent_memory__baseline_top50" / "daily_eval_report.json",
                _make_subject_report(
                    subject_id="agent_memory",
                    subject_name="Agent Memory",
                    subject_type="agent_memory",
                    config_group="baseline_top50",
                    run_date="2026-11-29",
                    selection_key="daily-v1",
                    q_outcomes=[
                        (
                            "locomo",
                            "q1",
                            "single_fact_recall",
                            1.0,
                            True,
                            "succeeded",
                            "对",
                        ),
                        (
                            "locomo",
                            "q2",
                            "temporal_reasoning",
                            0.0,
                            False,
                            "succeeded",
                            "错",
                        ),
                        (
                            "beam",
                            "q3",
                            "summarization",
                            0.5,
                            None,
                            "succeeded",
                            "0.500",
                        ),
                    ],
                    llm_tokens=10000,
                    embed_tokens=500,
                    wall_seconds=120.0,
                    llm_hit_pct=20.0,
                    embed_hit_pct=50.0,
                ),
            )

            today = reports_root / "2026-11-30"
            # Today daily-v1:
            # - Agent Memory baseline: q1=1.0, q2=0.0, q3=0.5 -> mean 50.0%
            # - Resurface competitor:  q1=1.0, q2=1.0, q3=0.25 -> mean 75.0%
            #   => q2 is baseline_loss (Resurface beat baseline -> MUST be sorted first!)
            #   => q3 is baseline_win  (baseline beat Resurface)
            #   => q1 is unanimous     (excluded from diffs)
            for folder, rep in (
                (
                    "agent_memory__baseline_top50",
                    _make_subject_report(
                        subject_id="agent_memory",
                        subject_name="Agent Memory",
                        subject_type="agent_memory",
                        config_group="baseline_top50",
                        run_date="2026-11-30",
                        selection_key="daily-v1",
                        q_outcomes=[
                            (
                                "locomo",
                                "q1",
                                "single_fact_recall",
                                1.0,
                                True,
                                "succeeded",
                                "对",
                            ),
                            (
                                "locomo",
                                "q2",
                                "temporal_reasoning",
                                0.0,
                                False,
                                "succeeded",
                                "错",
                            ),
                            (
                                "beam",
                                "q3",
                                "summarization",
                                0.5,
                                None,
                                "succeeded",
                                "0.500",
                            ),
                        ],
                        llm_tokens=12000,
                        embed_tokens=600,
                        wall_seconds=110.0,
                        llm_hit_pct=35.0,
                        embed_hit_pct=70.0,
                    ),
                ),
                (
                    "resurface__resurface_default_top50",
                    _make_subject_report(
                        subject_id="resurface",
                        subject_name="Resurface",
                        subject_type="competitor",
                        config_group="resurface_default_top50",
                        run_date="2026-11-30",
                        selection_key="daily-v1",
                        q_outcomes=[
                            (
                                "locomo",
                                "q1",
                                "single_fact_recall",
                                1.0,
                                True,
                                "succeeded",
                                "对",
                            ),
                            (
                                "locomo",
                                "q2",
                                "temporal_reasoning",
                                1.0,
                                True,
                                "succeeded",
                                "对",
                            ),
                            (
                                "beam",
                                "q3",
                                "summarization",
                                0.25,
                                None,
                                "succeeded",
                                "0.250",
                            ),
                        ],
                        llm_tokens=4000,
                        embed_tokens=600,
                        wall_seconds=45.0,
                        llm_hit_pct=50.0,
                        embed_hit_pct=90.0,
                    ),
                ),
                # Separate 8-question smoke run on the SAME day -> must be isolated into a second group!
                (
                    "agent_memory__baseline_top50__smoke",
                    _make_subject_report(
                        subject_id="agent_memory",
                        subject_name="Agent Memory",
                        subject_type="agent_memory",
                        config_group="baseline_top50",
                        run_date="2026-11-30",
                        selection_key="local-mini8-v1",
                        q_outcomes=[
                            (
                                "locomo",
                                "s1",
                                "single_fact_recall",
                                1.0,
                                True,
                                "succeeded",
                                "对",
                            ),
                        ],
                        llm_tokens=1000,
                        embed_tokens=100,
                        wall_seconds=15.0,
                        llm_hit_pct=10.0,
                        embed_hit_pct=10.0,
                    ),
                ),
            ):
                _write_json(today / folder / "daily_eval_report.json", rep)
                (today / folder / "daily_eval_report.md").write_text(
                    "# rep\n", encoding="utf-8"
                )
                (today / folder / "daily_eval_report.html").write_text(
                    "<html></html>", encoding="utf-8"
                )

            # Add a corrupted sibling report -> must be recorded in skipped_runs without crashing
            (today / "broken__run").mkdir(parents=True)
            (today / "broken__run" / "daily_eval_report.json").write_text(
                "{broken", encoding="utf-8"
            )

            summary, paths = generate_daily_summary(
                today,
                run_date="2026-11-30",
                generated_at="2026-11-30T06:00:00+08:00",
            )
            self.assertEqual(summary["schema_version"], DAILY_SUMMARY_SCHEMA_VERSION)
            self.assertEqual(summary["report_kind"], DAILY_SUMMARY_KIND)
            self.assertEqual(summary["total_subject_runs"], 3)
            self.assertEqual(summary["selection_group_count"], 2)
            self.assertEqual(len(summary["skipped_runs"]), 1)
            self.assertEqual(summary["skipped_runs"][0]["run_dir"], "broken__run")

            # Deterministic SHA-256
            summary2 = build_daily_summary(
                today,
                run_date="2026-11-30",
                generated_at="2026-11-30T06:00:00+08:00",
            )
            self.assertEqual(
                summary["summary_content_sha256"], summary2["summary_content_sha256"]
            )

            # Group 0 must be daily-v1 (2 subjects), Group 1 is local-mini8-v1 (1 subject)
            g_daily = summary["selection_groups"][0]
            g_smoke = summary["selection_groups"][1]
            self.assertEqual(g_daily["selection_key"], "daily-v1")
            self.assertEqual(g_daily["subject_count"], 2)
            self.assertEqual(g_smoke["selection_key"], "local-mini8-v1")
            self.assertEqual(g_smoke["subject_count"], 1)

            # Check deltas in overview
            ov = {row["subject_id"]: row for row in g_daily["1_overview"]}
            self.assertTrue(ov["agent_memory"]["is_baseline"])
            self.assertAlmostEqual(ov["agent_memory"]["delta_vs_prev_percent"], 0.0)
            self.assertAlmostEqual(ov["resurface"]["delta_vs_baseline_percent"], 25.0)
            self.assertIsNone(ov["resurface"]["delta_vs_prev_percent"])

            # Check question diffs: q2=baseline_loss (first), q3=baseline_win (second), q1 excluded
            diffs = g_daily["5_question_diffs"]
            self.assertEqual(diffs["total_questions"], 3)
            self.assertEqual(diffs["all_agree_count"], 1)
            self.assertEqual(diffs["diff_count"], 2)
            self.assertEqual(diffs["baseline_loss_count"], 1)
            self.assertEqual(diffs["baseline_win_count"], 1)
            self.assertEqual(diffs["questions"][0]["query_id"], "q2")
            self.assertEqual(diffs["questions"][0]["category"], "baseline_loss")
            self.assertEqual(diffs["questions"][1]["query_id"], "q3")
            self.assertEqual(diffs["questions"][1]["category"], "baseline_win")

            # All 3 files written and contain all 5 sections
            for key, fname in zip(
                ("json_path", "markdown_path", "html_path"), SUMMARY_FILENAMES
            ):
                p = Path(paths[key])
                self.assertTrue(p.is_file())
                self.assertEqual(p.name, fname)

            md = render_daily_summary_markdown(summary)
            html = render_daily_summary_html(summary)
            for heading in (
                "1. 当日总览对比",
                "2. 分数据集 & 分题型得分矩阵",
                "3. 分阶段 Token 消耗与耗时对比",
                "4. LLM 缓存与 Embedding 缓存命中率对比",
                "5. 差异题聚焦",
            ):
                self.assertIn(heading, md)
            for heading in (
                "1. 当日总览对比",
                "2. 分数据集 &amp; 分题型得分矩阵",
                "3. 分阶段 Token 消耗与耗时对比",
                "4. LLM 缓存与 Embedding 缓存命中率对比",
                "5. 差异题聚焦",
            ):
                self.assertIn(heading, html)
            self.assertIn("# 每日评测汇总报告 —", md)
            self.assertIn("每日评测汇总报告 ·", html)
            self.assertIn("基线落后（需关注）", md)
            self.assertIn("基线落后（需关注）", html)
            for internal_jargon in (
                "固定格式报告",
                "Schema v",
                "灌历史",
                "低于基线",
                "二元",
                "查库",
            ):
                self.assertNotIn(internal_jargon, md)
                self.assertNotIn(internal_jargon, html)
            # HTML also renders skipped_runs warning banner
            self.assertIn("broken__run", html)

    def test_summary_resilience_label_uniqueness_cutoff_and_prev_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            # Non-existent date_dir must fail closed and NOT create the directory (Required #9)
            missing_dir = reports_root / "2026-11-99"
            with self.assertRaises(FileNotFoundError):
                generate_daily_summary(missing_dir)
            self.assertEqual(summary_main([str(missing_dir)]), 2)
            self.assertFalse(missing_dir.exists())

            # Previous day has 2 complete runs: b_first (02:00, 60%) and a_rerun (05:00, 75%).
            # Chronological ordering must pick a_rerun (75%), NOT alphabetical b_first (60%)!
            prev_day = reports_root / "2026-11-29"
            for folder, started, score_q2 in (
                ("agent_memory__baseline__b_first", "2026-11-29T02:00:00+08:00", 0.0),
                ("agent_memory__baseline__a_rerun", "2026-11-29T05:00:00+08:00", 1.0),
            ):
                rep = _make_subject_report(
                    subject_id="agent_memory",
                    subject_name="Agent Memory",
                    subject_type="agent_memory",
                    config_group="baseline",
                    run_date="2026-11-29",
                    selection_key="daily-v1",
                    q_outcomes=[
                        ("ds1", "q1", "famA", 1.0, True, "succeeded", "对"),
                        (
                            "ds2",
                            "q1",
                            "famA",
                            score_q2,
                            score_q2 == 1.0,
                            "succeeded",
                            "对" if score_q2 else "错",
                        ),
                    ],
                    llm_tokens=100,
                    embed_tokens=10,
                    wall_seconds=10.0,
                    llm_hit_pct=0.0,
                    embed_hit_pct=0.0,
                )
                rep["1_test_subject"]["started_at"] = started
                # Also test null selection_key normalization on both days
                rep["1_test_subject"]["selection"]["selection_key"] = None
                _write_json(prev_day / folder / "daily_eval_report.json", rep)

            # Previous day also has a bogus bool planned_questions=True -> must be ignored!
            bool_rep = _make_subject_report(
                subject_id="agent_memory",
                subject_name="Agent Memory",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-11-29",
                selection_key="daily-v1",
                q_outcomes=[("ds1", "q1", "famA", 0.0, False, "succeeded", "错")],
                llm_tokens=10,
                embed_tokens=0,
                wall_seconds=1.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            bool_rep["1_test_subject"]["started_at"] = "2026-11-29T09:00:00+08:00"
            bool_rep["1_test_subject"]["selection"]["selection_key"] = None
            bool_rep["3_question_results_and_accuracy"]["overall_accuracy"][
                "planned_questions"
            ] = True
            bool_rep["3_question_results_and_accuracy"]["overall_accuracy"][
                "succeeded_questions"
            ] = True
            _write_json(
                prev_day / "agent_memory__baseline__c_bool" / "daily_eval_report.json",
                bool_rep,
            )

            today = reports_root / "2026-11-30"
            # Two colliding dirs with missing subject_name: agent_memory__baseline__r1 (stripped tag 'r1') and 'r1'
            # Also tests: same query_id 'q1' in ds1 and ds2 under same family 'famA' -> question_count == 2!
            # Also tests: multi-cutoff with is_primary_cutoff=True on top_k=10 and False on top_k=50 (and missing top-level primary_cutoff)
            rep_a = _make_subject_report(
                subject_id="agent_memory",
                subject_name="",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-11-30",
                selection_key="daily-v1",
                q_outcomes=[
                    ("ds1", "q1", "famA", 1.0, True, "succeeded", "对"),
                    ("ds2", "q1", "famA", 0.5, None, "succeeded", "0.500"),
                ],
                llm_tokens=200,
                embed_tokens=20,
                wall_seconds=20.0,
                llm_hit_pct=10.0,
                embed_hit_pct=20.0,
            )
            rep_a["1_test_subject"]["selection"]["selection_key"] = None
            rep_a["5_question_duration_by_stage"]["summary"] = (
                None  # null summary must NOT crash!
            )
            del rep_a["3_question_results_and_accuracy"]["primary_cutoff"]
            del rep_a["2_config_group"]["primary_cutoff"]
            for q in rep_a["3_question_results_and_accuracy"]["questions"]:
                q["top_k"] = 10
                q["is_primary_cutoff"] = True
            # Add non-primary top_k=50 duplicate row that must be excluded
            rep_a["3_question_results_and_accuracy"]["questions"].append(
                {
                    **rep_a["3_question_results_and_accuracy"]["questions"][0],
                    "top_k": 50,
                    "is_primary_cutoff": False,
                    "score": 0.0,
                    "result_label": "错",
                }
            )
            _write_json(
                today / "agent_memory__baseline__r1" / "daily_eval_report.json", rep_a
            )

            # Second run in folder 'r1' (collides with stripped tag 'r1') + incomplete 1/2 getting 100%
            rep_b = _make_subject_report(
                subject_id="agent_memory",
                subject_name="",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-11-30",
                selection_key="daily-v1",
                q_outcomes=[
                    ("ds1", "q1", "famA", 1.0, True, "succeeded", "对"),
                    ("ds2", "q1", "famA", None, None, "failed", "未完成(failed)"),
                ],
                llm_tokens=50,
                embed_tokens=5,
                wall_seconds=5.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            rep_b["1_test_subject"]["selection"]["selection_key"] = None
            _write_json(today / "r1" / "daily_eval_report.json", rep_b)

            # Partially malformed report (all 6 top-level dicts present, but missing overall_accuracy)
            _write_json(
                today / "malformed__partial" / "daily_eval_report.json",
                {
                    "1_test_subject": {"subject_id": "x"},
                    "2_config_group": {"config_group": "g"},
                    "3_question_results_and_accuracy": {},
                    "4_question_token_usage_by_stage": {},
                    "5_question_duration_by_stage": {},
                    "6_cache_hit_rate_stats": {},
                },
            )

            summary, _ = generate_daily_summary(today, run_date="2026-11-30")
            self.assertEqual(summary["total_subject_runs"], 2)
            self.assertEqual(summary["active_subject_runs"], 1)
            self.assertEqual(summary["archived_subject_runs"], 1)
            self.assertEqual(len(summary["skipped_runs"]), 1)
            self.assertEqual(
                summary["skipped_runs"][0]["run_dir"], "malformed__partial"
            )

            g = summary["selection_groups"][0]
            self.assertEqual(g["selection_key"], "unknown")
            # Default latest-valid-run view selects complete rep_a (75%) and folds incomplete r1 into historical_runs
            self.assertEqual(len(g["subject_labels"]), 1)
            self.assertEqual(len(g["historical_runs"]), 1)
            self.assertEqual(g["historical_runs"][0]["run_dir"], "r1")
            self.assertEqual(
                g["historical_runs"][0]["archive_reason"], "未完成/部分失败"
            )

            # Chronological previous score was a_rerun = 100.0% (not b_first = 50.0%);
            # today's complete rep_a is 75.0% -> delta_vs_prev must be -25.0%!
            ov_by_dir = {row["run_dir"]: row for row in g["1_overview"]}
            self.assertAlmostEqual(
                ov_by_dir["agent_memory__baseline__r1"]["delta_vs_prev_percent"], -25.0
            )
            # Family count across (ds1, q1) and (ds2, q1) must be 2, and non-primary top_k=50 excluded!
            fam_row = g["2_accuracy_matrix"]["by_family"][0]
            self.assertEqual(fam_row["question_count"], 2)
            rep_a_label = ov_by_dir["agent_memory__baseline__r1"]["label"]
            self.assertEqual(fam_row["per_subject"][rep_a_label]["succeeded_count"], 2)
            self.assertAlmostEqual(
                fam_row["per_subject"][rep_a_label]["mean_score_percent"], 75.0
            )

            # HTML best_row card must pick complete rep_a (75.00%) and fold r1 into collapsible history!
            html = render_daily_summary_html(summary)
            self.assertIn("75.00%", html)
            self.assertIn(
                f'<div class="val">75.00%</div><div class="sub">{rep_a_label}</div>',
                html,
            )
            self.assertIn("当日历史 / 未完成运行记录（共 1 次", html)
            self.assertIn("<code>r1</code>", html)
            self.assertIn("malformed__partial", html)
            # Banner CSS must use .warn-banner and never define standalone .warn{ that overrides .badge.warn
            self.assertIn('<div class="warn-banner">', html)
            self.assertIn(".warn-banner{", html)
            self.assertNotIn("\n.warn{", html)
            md = render_daily_summary_markdown(summary)
            self.assertIn("当日历史 / 未完成运行记录（共 1 次", md)
            self.assertIn("`r1`", md)

            # Explicit include_all_runs=True keeps both same-day runs with strictly unique labels!
            summary_all = build_daily_summary(
                today, run_date="2026-11-30", include_all_runs=True
            )
            self.assertEqual(summary_all["active_subject_runs"], 2)
            self.assertEqual(summary_all["archived_subject_runs"], 0)
            g_all = summary_all["selection_groups"][0]
            self.assertEqual(len(set(g_all["subject_labels"])), 2)
            self.assertEqual(g_all["historical_runs"], [])
            # Even with both runs active, HTML best_row card still prefers complete rep_a (75.00%) over incomplete r1 (100.00%)!
            html_all = render_daily_summary_html(summary_all)
            ov_all = {row["run_dir"]: row for row in g_all["1_overview"]}
            rep_a_all_label = ov_all["agent_memory__baseline__r1"]["label"]
            self.assertIn(
                f'<div class="val">75.00%</div><div class="sub">{rep_a_all_label}</div>',
                html_all,
            )

    def test_duplicate_rank_preserves_gold_context_and_per_group_md_anchor(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            day_dir = Path(tmp) / "2026-12-01"
            rep_a = _make_subject_report(
                subject_id="agent_memory",
                subject_name="Agent Memory",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-12-01",
                selection_key="daily-v1",
                q_outcomes=[("ds1", "q1", "famA", 0.0, False, "succeeded", "错")],
                llm_tokens=100,
                embed_tokens=10,
                wall_seconds=10.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            # Two contexts share rank 1.0 (float); the second one is gold and must NOT be dropped!
            rep_a["3_question_results_and_accuracy"]["questions"][0][
                "retrieved_contexts"
            ] = [
                {"rank": 1.0, "is_gold": False, "content": "decoy chunk"},
                {"rank": 1.0, "is_gold": True, "content": "GOLD EVIDENCE TEXT"},
            ]
            rep_b = _make_subject_report(
                subject_id="resurface",
                subject_name="Resurface",
                subject_type="competitor",
                config_group="default",
                run_date="2026-12-01",
                selection_key="daily-v1",
                q_outcomes=[("ds1", "q1", "famA", 1.0, True, "succeeded", "对")],
                llm_tokens=100,
                embed_tokens=10,
                wall_seconds=10.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            # Second selection group to verify per-group Markdown back-links (#g2-s5)
            rep_c = _make_subject_report(
                subject_id="agent_memory",
                subject_name="Agent Memory",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-12-01",
                selection_key="smoke-v1",
                q_outcomes=[("ds1", "q2", "famA", 0.0, False, "succeeded", "错")],
                llm_tokens=50,
                embed_tokens=5,
                wall_seconds=5.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            rep_d = _make_subject_report(
                subject_id="resurface",
                subject_name="Resurface",
                subject_type="competitor",
                config_group="default",
                run_date="2026-12-01",
                selection_key="smoke-v1",
                q_outcomes=[("ds1", "q2", "famA", 1.0, True, "succeeded", "对")],
                llm_tokens=50,
                embed_tokens=5,
                wall_seconds=5.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            _write_json(
                day_dir / "agent_memory__baseline" / "daily_eval_report.json", rep_a
            )
            _write_json(
                day_dir / "resurface__default" / "daily_eval_report.json", rep_b
            )
            _write_json(
                day_dir / "agent_memory__baseline__s" / "daily_eval_report.json", rep_c
            )
            _write_json(
                day_dir / "resurface__default__s" / "daily_eval_report.json", rep_d
            )

            summary = build_daily_summary(day_dir, run_date="2026-12-01")
            g1 = summary["selection_groups"][0]
            diff_q1 = g1["5_question_diffs"]["questions"][0]
            ctxs = diff_q1["per_subject"]["Agent Memory (baseline)"]["top_contexts"]
            self.assertEqual(len(ctxs), 2)
            self.assertEqual(ctxs[0]["rank"], 1)
            self.assertTrue(ctxs[1]["is_gold"])
            self.assertEqual(ctxs[1]["content"], "GOLD EVIDENCE TEXT")

            md = render_daily_summary_markdown(summary)
            self.assertIn('<a id="g1-s5"></a>', md)
            self.assertIn('<a id="g2-s5"></a>', md)
            self.assertIn("[↑ 返回差异题聚焦](#g1-s5)", md)
            self.assertIn("[↑ 返回差异题聚焦](#g2-s5)", md)

            # Verify HTML layout upgrades: two-tier subject headers, merged 题目信息 column,
            # unified 对/错 badges, two-row cmp-head, safe **bold** rendering, and deduped competitor timestamp.
            rep_a["3_question_results_and_accuracy"]["questions"][0][
                "retrieved_contexts"
            ] = [
                {
                    "rank": 1,
                    "is_gold": True,
                    "timestamp": "2022-10-25T20:16:00+00:00",
                    "content": "[2022-10-25 20:16] assistant: GOLD EVIDENCE TEXT",
                }
            ]
            rep_b["3_question_results_and_accuracy"]["questions"][0]["model_answer"] = (
                "Final Answer: on **Wednesday, 5 October 2022** <script>x</script>"
            )
            _write_json(
                day_dir / "agent_memory__baseline" / "daily_eval_report.json", rep_a
            )
            _write_json(
                day_dir / "resurface__default" / "daily_eval_report.json", rep_b
            )
            summary2 = build_daily_summary(day_dir, run_date="2026-12-01")
            html2 = render_daily_summary_html(summary2)
            self.assertIn('<div class="th-main">Agent Memory</div>', html2)
            self.assertIn('<div class="th-sub">baseline</div>', html2)
            self.assertIn('<th class="col-qinfo">题目信息</th>', html2)
            self.assertIn('<span class="badge up">对</span>', html2)
            self.assertIn('<span class="badge down">错</span>', html2)
            self.assertIn("<div class='cmp-title'>", html2)
            self.assertIn("<div class='cmp-status'>", html2)
            self.assertIn("<strong>Wednesday, 5 October 2022</strong>", html2)
            self.assertNotIn("<script>x</script>", html2)
            # Duplicate leading ISO timestamp must be suppressed when content already starts with [2022-10-25 ...]
            self.assertNotIn("<code>2022-10-25T20:16:00+00:00</code>", html2)

    def test_prev_complete_scores_excludes_legacy_fork_and_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            prev_day = reports_root / "2026-11-29"
            # Official main baseline (50%) at 02:00
            official = _make_subject_report(
                subject_id="agent_memory",
                subject_name="Agent Memory",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-11-29",
                selection_key="daily-v1",
                q_outcomes=[
                    ("locomo", "q1", "single_fact_recall", 1.0, True, "succeeded", "对"),
                    ("locomo", "q2", "temporal_reasoning", 0.0, False, "succeeded", "错"),
                ],
                llm_tokens=100,
                embed_tokens=10,
                wall_seconds=10.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            official["1_test_subject"]["started_at"] = "2026-11-29T02:00:00+08:00"
            _write_json(
                prev_day / "agent_memory__baseline__01" / "daily_eval_report.json",
                official,
            )

            # Later legacy Fork report (100%) at 05:00 WITHOUT is_custom_branch boolean
            fork_rep = _make_subject_report(
                subject_id="agent_memory",
                subject_name="Agent Memory",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-11-29",
                selection_key="daily-v1",
                q_outcomes=[
                    ("locomo", "q1", "single_fact_recall", 1.0, True, "succeeded", "对"),
                    ("locomo", "q2", "temporal_reasoning", 1.0, True, "succeeded", "对"),
                ],
                llm_tokens=100,
                embed_tokens=10,
                wall_seconds=10.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            fork_rep["1_test_subject"]["started_at"] = "2026-11-29T05:00:00+08:00"
            fork_rep["1_test_subject"]["repository"] = (
                "https://gitcode.com/alice/agent-memory.git"
            )
            fork_rep["1_test_subject"].pop("is_custom_branch", None)
            fork_rep["1_test_subject"].pop("is_official_main", None)
            _write_json(
                prev_day / "agent_memory__baseline__02_fork" / "daily_eval_report.json",
                fork_rep,
            )

            # Later smoke report (100%) at 06:00
            smoke_rep = _make_subject_report(
                subject_id="agent_memory",
                subject_name="Agent Memory",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-11-29",
                selection_key="daily-v1",
                q_outcomes=[
                    ("locomo", "q1", "single_fact_recall", 1.0, True, "succeeded", "对"),
                ],
                llm_tokens=100,
                embed_tokens=10,
                wall_seconds=10.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            smoke_rep["1_test_subject"]["started_at"] = "2026-11-29T06:00:00+08:00"
            _write_json(
                prev_day / "agent_memory__baseline__smoke" / "daily_eval_report.json",
                smoke_rep,
            )

            # Today (2026-11-30): official main gets 50% -> delta_vs_prev MUST be 0.0 (comparing against 02:00 official, NOT fork or smoke)
            today = reports_root / "2026-11-30"
            today_rep = _make_subject_report(
                subject_id="agent_memory",
                subject_name="Agent Memory",
                subject_type="agent_memory",
                config_group="baseline",
                run_date="2026-11-30",
                selection_key="daily-v1",
                q_outcomes=[
                    ("locomo", "q1", "single_fact_recall", 1.0, True, "succeeded", "对"),
                    ("locomo", "q2", "temporal_reasoning", 0.0, False, "succeeded", "错"),
                ],
                llm_tokens=100,
                embed_tokens=10,
                wall_seconds=10.0,
                llm_hit_pct=0.0,
                embed_hit_pct=0.0,
            )
            _write_json(
                today / "agent_memory__baseline" / "daily_eval_report.json",
                today_rep,
            )

            summary = build_daily_summary(today, run_date="2026-11-30")
            row = summary["selection_groups"][0]["1_overview"][0]
            self.assertAlmostEqual(row["delta_vs_prev_percent"], 0.0)


if __name__ == "__main__":
    unittest.main()
