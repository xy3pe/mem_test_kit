"""Integration tests for daily suite orchestration, locks, preflight, and report lifecycle."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.hashing import sha256_file
from mem_eval_workbench.daily import (
    run_target_bootstrap,
    runner,
    runner_preflight,
)
from mem_eval_workbench.daily.suite_config import load_suite_config


def _make_sample_report(
    run_dir: Path,
    *,
    subject_id: str,
    config_group: str,
    score_pct: float = 80.0,
    run_date: str = "2026-11-30",
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 1,
        "generated_at": f"{run_date}T08:00:00+08:00",
        "1_test_subject": {
            "subject_id": subject_id,
            "subject_name": subject_id.title(),
            "subject_type": "agent_memory" if subject_id == "agent_memory" else "competitor",
            "commit": "abcdef123456",
            "run_date": run_date,
            "total_wall_seconds": 30.0,
            "selection": {"selection_key": "daily-v2"},
        },
        "2_config_group": {
            "config_group": config_group,
            "primary_cutoff": 50,
            "cutoffs": [50],
            "method_fingerprint": f"fp-{subject_id}-{config_group}",
            "llm": {"model": "Test-LLM", "endpoint": "http://127.0.0.1:8000/v1"},
            "embedding": {"model": "bge-m3:567m", "dimensions": 1024},
            "system_params": {"infer": True},
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": 50,
            "overall_accuracy": {
                "planned_questions": 2,
                "succeeded_questions": 2,
                "overall_mean_score_percent": score_pct,
            },
            "by_source": {
                "longmemeval": {
                    "planned_questions": 2,
                    "succeeded_questions": 2,
                    "mean_score_percent": score_pct,
                }
            },
            "questions": [
                {
                    "source_id": "longmemeval",
                    "query_id": "q1",
                    "question": "Q1",
                    "reference_answers": ["A1"],
                    "status": "succeeded",
                    "score": score_pct / 100.0,
                    "passed": score_pct >= 50.0,
                    "top_k": 50,
                    "is_primary_cutoff": True,
                }
            ],
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "all_llm": {"total_tokens": 500},
                "all_embedding": {"total_tokens": 100},
            },
            "questions": [],
        },
        "5_question_duration_by_stage": {"questions": [], "latency_profile": {}},
        "6_cache_hit_rate_stats": {
            "llm_cache": {"hit_rate_percent": 40.0},
            "embedding_cache": {"item_hit_rate_percent": 75.0},
        },
    }
    atomic_write_json(run_dir / "daily_eval_report.json", doc)
    (run_dir / "daily_eval_report.md").write_text("# Report\n", encoding="utf-8")
    (run_dir / "daily_eval_report.html").write_text("<html>report</html>\n", encoding="utf-8")


class DailyPipelineRunnerTests(unittest.TestCase):
    """Integration tests for ``run_daily_suite`` orchestration, isolation, locks, and webhooks."""

    def test_execution_plan_failure_isolation_and_incremental_index_merge(self) -> None:
        suite = load_suite_config(env={})
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            plan = runner.build_execution_plan(
                suite,
                run_date="2026-11-30",
                reports_root=reports_root,
                target_ids=(
                    "agent_memory__baseline_top50",
                    "agent_memory__infer_false_keyword_top50",
                ),
            )
            self.assertEqual(len(plan["targets"]), 2)
            self.assertEqual(plan["targets"][0]["target_id"], "agent_memory__baseline_top50")

            invocations: list[tuple[str, str]] = []

            def fake_exec(cmd: list[str], cwd: Path, env: dict[str, str]) -> int:
                _ = cwd, env
                target_id = cmd[cmd.index("--target") + 1]
                action = "prepare" if "prepare" in cmd else "run"
                out_dir = Path(cmd[cmd.index(action) + 1])
                invocations.append((action, target_id))
                if action == "prepare":
                    return 0
                if target_id == "agent_memory__baseline_top50":
                    _make_sample_report(
                        out_dir,
                        subject_id="agent_memory",
                        config_group="baseline_top50",
                        score_pct=85.0,
                    )
                    return 0
                return 1

            rc, summary = runner.run_daily_suite(
                suite,
                options=runner.DailyRunOptions(
                    run_date="2026-11-30",
                    reports_root=reports_root,
                    target_ids=(
                        "agent_memory__baseline_top50",
                        "agent_memory__infer_false_keyword_top50",
                    ),
                    executor=fake_exec,
                ),
            )
            self.assertEqual(rc, 1)
            self.assertEqual(
                [tid for act, tid in invocations if act == "run"],
                [
                    "agent_memory__baseline_top50",
                    "agent_memory__infer_false_keyword_top50",
                ],
            )
            self.assertEqual(len(summary["entries"]), 2)
            self.assertEqual(summary["entries"][0]["status"], "succeeded")
            self.assertEqual(summary["entries"][1]["status"], "failed")
            date_dir = reports_root / "2026-11-30"
            self.assertTrue((date_dir / "daily-suite-index.json").is_file())
            self.assertTrue((date_dir / "daily-summary.json").is_file())
            self.assertTrue((reports_root / "daily-trend.json").is_file())

            # Incremental rerun of the failed target into an append-only dir preserves
            # the earlier succeeded target entry in daily-suite-index.json.
            def fake_retry(cmd: list[str], cwd: Path, env: dict[str, str]) -> int:
                _ = cwd, env
                action = "prepare" if "prepare" in cmd else "run"
                if action == "prepare":
                    return 0
                out_dir = Path(cmd[cmd.index("run") + 1])
                _make_sample_report(
                    out_dir,
                    subject_id="agent_memory",
                    config_group="infer_false_keyword_top50",
                    score_pct=78.0,
                )
                return 0

            rc2, _ = runner.run_daily_suite(
                suite,
                options=runner.DailyRunOptions(
                    run_date="2026-11-30",
                    reports_root=reports_root,
                    target_ids=("agent_memory__infer_false_keyword_top50",),
                    executor=fake_retry,
                ),
            )
            self.assertEqual(rc2, 0)
            merged_idx = json.loads((date_dir / "daily-suite-index.json").read_text("utf-8"))
            succeeded = {
                row["target_id"] for row in merged_idx["reports"] if row["status"] == "succeeded"
            }
            self.assertIn("agent_memory__baseline_top50", succeeded)
            self.assertIn("agent_memory__infer_false_keyword_top50", succeeded)

    def test_append_only_out_dir_auto_suffix_and_global_lock(self) -> None:
        suite = load_suite_config(env={})
        target = suite.select_targets(target_ids=("agent_memory__baseline_top50",))[0]
        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            date_dir = reports_root / "2026-11-30"
            first = runner.allocate_append_only_out_dir(date_dir, target)
            self.assertEqual(first.name, "agent_memory__baseline_top50")
            _make_sample_report(
                first, subject_id="agent_memory", config_group="baseline_top50", score_pct=80.0
            )
            second = runner.allocate_append_only_out_dir(date_dir, target)
            self.assertNotEqual(second, first)
            self.assertTrue(second.name.startswith("agent_memory__baseline_top50__"))

            tagged_dir = runner.allocate_append_only_out_dir(date_dir, target, run_tag="exp_a")
            self.assertEqual(tagged_dir.name, "agent_memory__baseline_top50__exp_a")

            # Global lock rejects overlapping suite invocation.
            lock_path = reports_root / ".daily-suite.lock"
            with lock_path.open("a", encoding="utf-8") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    with self.assertRaises(SystemExit):
                        runner.run_daily_suite(
                            suite,
                            options=runner.DailyRunOptions(
                                run_date="2026-11-30",
                                reports_root=reports_root,
                                target_ids=("agent_memory__baseline_top50",),
                                executor=lambda _c, _d, _e: 0,
                            ),
                        )
                finally:
                    fcntl.flock(holder, fcntl.LOCK_UN)

    def test_competitor_auto_prepares_frozen_selection_and_fires_webhook(self) -> None:
        suite = load_suite_config(env={})
        received_webhooks: list[dict[str, Any]] = []

        class _FakeResp:
            status = 200

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

            @staticmethod
            def read() -> bytes:
                return b"ok"

        def fake_open(_self: Any, req: urllib.request.Request, timeout: float = 10.0) -> _FakeResp:
            _ = timeout
            received_webhooks.append(json.loads((req.data or b"{}").decode("utf-8")))
            return _FakeResp()

        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            seen_cmds: list[list[str]] = []

            def fake_exec(cmd: list[str], cwd: Path, env: dict[str, str]) -> int:
                _ = cwd, env
                seen_cmds.append(list(cmd))
                if "prepare" in cmd:
                    frozen = Path(cmd[cmd.index("prepare") + 1])
                    frozen.mkdir(parents=True, exist_ok=True)
                    cfg_sha = sha256_file(suite.targets[0].sampling_config)
                    atomic_write_json(
                        frozen / "mini8-selection-manifest.json",
                        {
                            "config_sha256": cfg_sha,
                            "longmemeval_granularity": "turn",
                            "sources": {"longmemeval": {"query_count": 1, "history_count": 1}},
                        },
                    )
                    (frozen / "artifacts/canonical/queries").mkdir(parents=True, exist_ok=True)
                    (frozen / "artifacts/canonical/histories").mkdir(parents=True, exist_ok=True)
                    (frozen / "artifacts/canonical/queries/q1.json").write_text("{}", "utf-8")
                    (frozen / "artifacts/canonical/histories/h1.json").write_text("{}", "utf-8")
                    return 0
                if "mem_eval_workbench.daily.competitors.memory_run" in cmd:
                    return 0
                if "mem_eval_workbench.daily.competitors.score" in cmd:
                    out_dir = Path(cmd[cmd.index("--out") + 1])
                    _make_sample_report(
                        out_dir,
                        subject_id="resurface",
                        config_group="resurface_default_top50",
                        score_pct=72.0,
                    )
                    return 0
                return 0

            with (
                mock.patch.dict(
                    os.environ,
                    {"DAILY_NOTIFY_WEBHOOK_URL": "http://127.0.0.1:9999/hook"},
                    clear=False,
                ),
                mock.patch.object(urllib.request.OpenerDirector, "open", fake_open),
            ):
                rc, summary = runner.run_daily_suite(
                    suite,
                    options=runner.DailyRunOptions(
                        run_date="2026-11-30",
                        reports_root=reports_root,
                        target_ids=("resurface__default_top50",),
                        executor=fake_exec,
                    ),
                )
            self.assertEqual(rc, 0, f"Unexpected summary: {summary}")
            self.assertTrue(any("prepare" in c for c in seen_cmds))
            self.assertTrue(
                any("mem_eval_workbench.daily.competitors.memory_run" in c for c in seen_cmds)
            )
            self.assertEqual(len(received_webhooks), 1)
            self.assertEqual(received_webhooks[0]["event"], "daily_evaluation_completed")
            self.assertEqual(received_webhooks[0]["status"], "succeeded")
            self.assertTrue(summary["notification"]["sent"])

    def test_commit_run_spec_backfill_and_strict_bool_coercion(self) -> None:
        self.assertTrue(run_target_bootstrap.parse_bool_param(True, default=False))
        self.assertFalse(run_target_bootstrap.parse_bool_param("false", default=True))
        self.assertTrue(run_target_bootstrap.parse_bool_param("1", default=False))
        with self.assertRaises(ValueError):
            run_target_bootstrap.parse_bool_param("maybe", default=False)

        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "run-spec.json"
            base_spec = {
                "run_date": "2026-11-30",
                "config_group": {
                    "embedding": {"model": "bge-m3", "digest": ""},
                    "cache_policy": {"cache_dir": ""},
                },
            }
            run_target_bootstrap.commit_run_spec(spec_path, base_spec)
            enriched = {
                "run_date": "2026-11-30",
                "config_group": {
                    "embedding": {"model": "bge-m3", "digest": "sha256:abc"},
                    "cache_policy": {"cache_dir": "/tmp/cache"},
                },
            }
            run_target_bootstrap.commit_run_spec(spec_path, enriched)
            persisted = json.loads(spec_path.read_text("utf-8"))
            self.assertEqual(persisted["config_group"]["embedding"]["digest"], "sha256:abc")
            self.assertEqual(persisted["config_group"]["cache_policy"]["cache_dir"], "/tmp/cache")

    def test_preflight_checks_offline_with_mocked_probes(self) -> None:
        suite = load_suite_config(env={})
        targets = suite.select_targets(target_ids=("agent_memory__baseline_top50",))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            sut_dir = root / "sut"
            cat_dir = root / "catalog"
            data_dir.mkdir()
            sut_dir.mkdir()
            cat_dir.mkdir()
            for fname in (
                "daily-v1-manifest.json",
                "daily-v1-queries.csv",
                "daily-v1-query-details.jsonl",
                "daily-v1-histories.csv",
            ):
                (cat_dir / fname).write_text("{}\n", encoding="utf-8")
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "API_KEY": "sk-unit-test",
                        "MINI8_DATA": str(data_dir),
                        "MINI8_SUT": str(sut_dir),
                        "MINI8_DAILY_V1_CATALOG": str(cat_dir),
                        "MINI8_BACKEND_MODE": "ephemeral-docker",
                        "MINI8_CACHE_DIR": str(root / "cache"),
                    },
                    clear=False,
                ),
                mock.patch.object(
                    runner_preflight,
                    "check_ephemeral_docker_ready",
                    return_value=(True, "docker ok"),
                ),
                mock.patch.object(
                    runner_preflight,
                    "endpoint_tcp_reachable",
                    return_value=(True, "127.0.0.1:8000", "ok"),
                ),
                mock.patch.object(
                    runner_preflight,
                    "probe_embedding_endpoint",
                    return_value=(True, "127.0.0.1:11434", "HTTP 200"),
                ),
                mock.patch.object(
                    runner_preflight,
                    "required_dataset_files",
                    return_value=([], None),
                ),
            ):
                report = runner_preflight.run_preflight(suite, targets, check_services=True)
        self.assertTrue(report["ok"], f"Unexpected preflight failure: {report['checks']}")
        self.assertTrue(all(item["ok"] for item in report["checks"]))


if __name__ == "__main__":
    unittest.main()
