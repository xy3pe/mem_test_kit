"""Unit tests for experiment closure (config diff, trend anchors, MCP host/services)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mem_eval.benchmark.registry import parse_sampling_config
from mem_eval_workbench.mcp import host as mcp_host
from mem_eval_workbench.mcp.services import DEFAULT_MCP_HOST_ENTRYPOINT, TaskMemoryServices
from mem_eval_workbench.reporting import diff as daily_diff
from mem_eval_workbench.reporting import trend_html as daily_trend_html


def _minimal_report(
    run_date: str,
    commit: str,
    *,
    judge_model: str = "DeepSeek-V4.1",
    infer: bool = True,
    score: float = 0.8,
) -> dict[str, Any]:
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
            "config_group": "baseline_top50",
            "primary_cutoff": 50,
            "cutoffs": [50],
            "method_fingerprint": f"fp-baseline-{infer}",
            "llm": {"model": "DeepSeek-V4.1", "endpoint": "http://127.0.0.1:8000/v1"},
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


class ExperimentClosureAndMcpTests(unittest.TestCase):
    """Tests for targeted sampling parsing, report diff/trend anchors, and MCP helpers."""

    def test_targeted_sampling_contract_parses_query_ids(self) -> None:
        doc = {
            "sampling": {
                "selection_key": "targeted-test",
                "selection_kind": "targeted",
                "targeted_query_ids": ["q_1", "q_2"],
                "sources": {
                    "personamem": {
                        "context_profile_id": "32k",
                        "family_query_quotas": {"preference": 1},
                    }
                },
            }
        }
        parsed = parse_sampling_config(doc)
        self.assertEqual(list(parsed), ["personamem"])
        self.assertEqual(parsed["personamem"].options["targeted_query_ids"], ("q_1", "q_2"))

    def test_diff_runs_includes_config_diff_and_judge_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp) / "base"
            head_dir = Path(tmp) / "head"
            base_dir.mkdir()
            head_dir.mkdir()
            (base_dir / "daily_eval_report.json").write_text(
                json.dumps(
                    _minimal_report(
                        "2026-12-04", "aaaa1111", judge_model="Judge-A", infer=True, score=1.0
                    )
                ),
                encoding="utf-8",
            )
            (head_dir / "daily_eval_report.json").write_text(
                json.dumps(
                    _minimal_report(
                        "2026-12-05", "bbbb2222", judge_model="Judge-B", infer=False, score=0.0
                    )
                ),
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

            html_offline = daily_diff.render_daily_diff_html(diff_doc)
            self.assertNotIn('id="diff-reeval-btn"', html_offline)

    def test_trend_html_renders_config_model_and_judge_change_anchors(self) -> None:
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

    def test_mcp_host_and_services_basic_contracts(self) -> None:
        self.assertTrue(callable(mcp_host.run_mcp_host))
        self.assertTrue(DEFAULT_MCP_HOST_ENTRYPOINT.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "memory-config.json"
            cfg_file.write_text(
                json.dumps({"memory_api": {"globals": {"add_infer": True}}}),
                encoding="utf-8",
            )
            services = TaskMemoryServices(root / "run-1", cfg_file, workers=2)
            self.assertNotIn("add_infer", services.profile["globals"])
            self.assertEqual(services.workers, 2)
            services.close()


if __name__ == "__main__":
    unittest.main()
