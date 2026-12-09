"""Unit tests for Phase 66 experiment closure: targeted query_ids, Config Diff, trend anchors, and 1D safe sweep."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "local-mini8"))
sys.path.insert(0, str(ROOT / "template"))

import daily_diff
import daily_trend_html
from evaluation.control import console_profiles as profiles
from evaluation.control import console_sampling as sampling


def _minimal_report(
    *,
    run_date: str,
    commit: str,
    config_group: str = "baseline_top50",
    llm_model: str = "DeepSeek-V4.1",
    judge_model: str = "DeepSeek-V4.1",
    infer: bool = True,
    score: float = 0.8,
):
    return {
        "schema_version": 1,
        "generated_at": f"{run_date}T08:00:00+08:00",
        "1_test_subject": {
            "subject_id": "agent_memory",
            "subject_name": "Agent Memory",
            "subject_type": "agent_memory",
            "commit": commit,
            "run_date": run_date,
            "total_wall_seconds": 120.0,
            "selection": {"selection_key": "daily-v1-422"},
        },
        "2_config_group": {
            "config_group": config_group,
            "primary_cutoff": 50,
            "cutoffs": [50],
            "method_fingerprint": f"fp-{config_group}-{infer}",
            "llm": {"model": llm_model, "endpoint": "http://127.0.0.1:8000/v1"},
            "judge_llm": {"model": judge_model, "endpoint": "http://127.0.0.1:8000/v1"},
            "embedding": {"model": "bge-m3:567m", "dimensions": 1024},
            "system_params": {"infer": infer, "classifier": "llm" if infer else "keyword"},
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": 50,
            "overall_accuracy": {
                "planned_questions": 1,
                "succeeded_questions": 1,
                "overall_mean_score_percent": score * 100.0,
            },
            "questions": [
                {
                    "source_id": "longmemeval",
                    "query_id": "lme_q1",
                    "question": "Where did Alice move?",
                    "reference_answers": ["Paris"],
                    "status": "succeeded",
                    "score": score,
                    "passed": score >= 0.5,
                    "top_k": 50,
                    "is_primary_cutoff": True,
                    "model_answer": "Paris" if score >= 0.5 else "London",
                    "diagnosis": {"code": "passed" if score >= 0.5 else "retrieval_miss"},
                }
            ],
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "all_llm": {"total_tokens": 1000},
                "all_embedding": {"total_tokens": 200},
            },
            "questions": [],
        },
        "5_question_duration_by_stage": {"questions": [], "latency_profile": {}},
        "6_cache_hit_rate_stats": {
            "llm_cache": {"hit_rate_percent": 50.0},
            "embedding_cache": {"item_hit_rate_percent": 80.0},
        },
    }


class ExperimentClosureUnitTests(unittest.TestCase):
    def test_targeted_sample_validation_contract_and_eval_set_store(self):
        validated = sampling.validate_sample({"kind": "targeted", "query_ids": ["q_1", "q_2", "q_1"]})
        self.assertEqual(validated["query_ids"], ["q_1", "q_2"])
        self.assertEqual(sampling.sample_count(validated), 2)

        path, doc = sampling.sampling_contract(ROOT, validated)
        self.assertIsNone(path)
        self.assertEqual(doc["sampling"]["selection_kind"], "targeted")
        self.assertTrue(doc["sampling"]["is_smoke"])
        self.assertEqual(doc["sampling"]["targeted_query_ids"], ["q_1", "q_2"])

        from evaluation.benchmark.source import parse_sampling_config

        parsed = parse_sampling_config(doc)
        self.assertTrue(parsed)
        self.assertEqual(
            next(iter(parsed.values())).options["targeted_query_ids"],
            ("q_1", "q_2"),
        )

        # Catalog-known query narrows sources to the exact dataset containing it.
        known_path, known_doc = sampling.sampling_contract(
            ROOT, {"kind": "targeted", "query_ids": ["persona:66:query:6"]}
        )
        self.assertIsNone(known_path)
        self.assertEqual(list(known_doc["sampling"]["sources"]), ["personamem"])
        known_parsed = parse_sampling_config(known_doc)
        self.assertEqual(list(known_parsed), ["personamem"])
        self.assertEqual(
            known_parsed["personamem"].options["targeted_query_ids"],
            ("persona:66:query:6",),
        )

        with self.assertRaisesRegex(ValueError, "至少需要"):
            sampling.validate_sample({"kind": "targeted", "query_ids": []})
        with self.assertRaisesRegex(ValueError, "无效的题目 ID"):
            sampling.validate_sample({"kind": "targeted", "query_ids": ["../bad"]})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            es = sampling.save_eval_set(root, ["q_1", "q_2"], label="退化题复测", source_run="2026-12-05/a")
            loaded = sampling.get_eval_set(root, es["id"])
            self.assertEqual(loaded["query_ids"], ["q_1", "q_2"])

    def test_diff_runs_includes_config_diff_judge_warning_and_console_reeval_button(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp) / "base"
            head_dir = Path(tmp) / "head"
            base_dir.mkdir()
            head_dir.mkdir()
            (base_dir / "daily_eval_report.json").write_text(
                json.dumps(_minimal_report(run_date="2026-12-04", commit="aaaa1111", judge_model="Judge-A", infer=True, score=1.0)),
                encoding="utf-8",
            )
            (head_dir / "daily_eval_report.json").write_text(
                json.dumps(_minimal_report(run_date="2026-12-05", commit="bbbb2222", judge_model="Judge-B", infer=False, score=0.0)),
                encoding="utf-8",
            )
            diff_doc = daily_diff.diff_runs(base_dir, head_dir)
            cfg_diff = diff_doc["config_diff"]
            self.assertFalse(cfg_diff["same"])
            self.assertTrue(cfg_diff["judge_changed"])
            paths = {c["path"] for c in cfg_diff["changes"]}
            self.assertIn("judge_model", paths)
            self.assertIn("system_params.infer", paths)

            md = daily_diff.render_daily_diff_markdown(diff_doc)
            self.assertIn("配置与模型差异", md)
            self.assertIn("Judge 判分模型发生变化", md)

            html_console = daily_diff.render_daily_diff_html(diff_doc, back_href="/#/tasks")
            self.assertIn("sec-cfg-diff", html_console)
            self.assertIn("diff-reeval-btn", html_console)
            self.assertIn('data-qid="lme_q1"', html_console)

            # Standalone offline HTML hides console-only re-eval button
            html_offline = daily_diff.render_daily_diff_html(diff_doc)
            self.assertNotIn('id="diff-reeval-btn"', html_offline)

    def test_trend_html_renders_config_model_and_judge_change_anchors(self):
        trend = {
            "generated_at": "2026-12-05T08:00:00+08:00",
            "date_count": 2,
            "report_count": 2,
            "primary_rows": [
                {
                    "run_date": "2026-12-04",
                    "batch_id": "2026-12-04_00-00-01",
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "config_group": "baseline_top50",
                    "selection_key": "daily-v1-422",
                    "commit": "aaaa1111",
                    "config_fingerprint": "1111aaaa",
                    "sut_model": "Model-A",
                    "judge_model": "Judge-A",
                    "overall_mean_score_percent": 72.0,
                    "is_complete": True,
                },
                {
                    "run_date": "2026-12-05",
                    "batch_id": "2026-12-05_00-00-01",
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "config_group": "baseline_top50",
                    "selection_key": "daily-v1-422",
                    "commit": "aaaa1111",
                    "config_fingerprint": "2222bbbb",
                    "sut_model": "Model-B",
                    "judge_model": "Judge-B",
                    "overall_mean_score_percent": 75.5,
                    "is_complete": True,
                },
            ],
            "archived_rows": [],
        }
        html = daily_trend_html.render_daily_trend_html(trend)
        self.assertIn("prevCfgFp", html)
        self.assertIn("prevJudge", html)
        self.assertIn("2222bbbb", html)
        self.assertIn("Judge-B", html)

    def test_1d_safe_sweep_expands_valid_variants_and_rejects_invalid_values(self):
        sp = profiles.validate_system_profile({
            "id": "base_canon",
            "name": "Base",
            "subject_id": "agent_memory",
            "cutoff": 50,
            "method": {
                "base_preset": "baseline_top50",
                "feature_packs": ["write_infer", "hybrid_recall"],
                "overrides": {},
            },
        })
        variants = profiles.preview_1d_sweep(sp, "cutoff", [10, 20, 50])
        self.assertEqual(len(variants), 3)
        self.assertEqual([v["profile"]["cutoff"] for v in variants], [10, 20, 50])
        self.assertEqual(len({v["config_fingerprint"] for v in variants}), 3)

        # Out-of-range cutoff rejected fail-closed before launch
        with self.assertRaises(ValueError):
            profiles.preview_1d_sweep(sp, "cutoff", [10, 999])

        # Forbidden non-method parameter rejected
        with self.assertRaisesRegex(ValueError, "禁止扫描"):
            profiles.preview_1d_sweep(sp, "workers", [2, 4])

    def test_report_code_source_label_and_task_cache_stats_extraction(self):
        import daily_report
        from evaluation.control import daily_console

        badge, meta = daily_report._format_code_source_label(
            {
                "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                "ref": "PR#572",
                "commit": "67f560751d8bc99e7fe6fcff1b77193c7f2a0b0f",
            }
        )
        self.assertEqual(badge, "openJiuwen/agent-memory @ PR#572")
        self.assertEqual(meta, "openJiuwen/agent-memory @ PR#572 (67f56075)")

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ("a" * 32)
            run = folder / "run"
            run.mkdir(parents=True)
            (folder / "task.json").write_text(
                json.dumps(
                    {
                        "id": "a" * 32,
                        "status": "succeeded",
                        "planned": 1,
                        "completed": 1,
                        "has_report": True,
                        "config": {
                            "subject_id": "agent_memory",
                            "name": "Test",
                            "sample": "one",
                            "cutoff": 50,
                            "model": "DeepSeek",
                            "cache": {"llm": True, "embedding": True},
                        },
                    }
                ),
                encoding="utf-8",
            )
            (run / "daily_eval_report.json").write_text(
                json.dumps(
                    {
                        "1_test_subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "commit": "67f560751d8b",
                        },
                        "2_config_group": {"config_group": "baseline_top50"},
                        "3_question_results_and_accuracy": {
                            "overall_accuracy": {
                                "planned_questions": 1,
                                "succeeded_questions": 1,
                                "overall_mean_score_percent": 100.0,
                            }
                        },
                        "6_cache_hit_rate_stats": {
                            "llm_cache": {
                                "lookups": 704,
                                "hits": 48,
                                "hit_rate_percent": 6.82,
                            },
                            "embedding_cache": {
                                "item_lookups": 1897,
                                "item_hits": 1078,
                                "item_hit_rate_percent": 56.83,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            inspected = daily_console.inspect_task(folder)
            self.assertEqual(
                inspected["cache_stats"]["llm"],
                {"hits": 48, "total": 704, "hit_rate_percent": 6.82},
            )
            self.assertEqual(
                inspected["cache_stats"]["embedding"],
                {"hits": 1078, "total": 1897, "hit_rate_percent": 56.83},
            )

            # Live cache-events fallback for running tasks without final report
            live_run = Path(tmp) / "live_run"
            ev_dir = live_run / "canonical-worker" / "history_build" / "h1"
            ev_dir.mkdir(parents=True)
            (ev_dir / "cache-events.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"stage": "extract", "cache_status": "hit", "lookups": 1, "hits": 1, "misses": 0}),
                        json.dumps({"stage": "extract", "cache_status": "miss", "lookups": 1, "hits": 0, "misses": 1}),
                        json.dumps({"stage": "embedding", "cache_status": "hit", "lookups": 4, "hits": 3, "misses": 1}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            live_stats = daily_console._extract_task_cache_stats(live_run, is_running=True)
            self.assertEqual(live_stats["llm"]["hits"], 1)
            self.assertEqual(live_stats["llm"]["total"], 2)
            self.assertEqual(live_stats["llm"]["hit_rate_percent"], 50.0)
            self.assertEqual(live_stats["embedding"]["hits"], 3)
            self.assertEqual(live_stats["embedding"]["total"], 4)
            self.assertEqual(live_stats["embedding"]["hit_rate_percent"], 75.0)


if __name__ == "__main__":
    unittest.main()
