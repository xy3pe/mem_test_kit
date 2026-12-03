"""Integration tests for Phase 47: diff CLI, trend HTML, bad env resilience, and daily_update non-SUT degradation."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_runner import (  # noqa: E402
    _evaluate_post_run_regressions,
    build_daily_trend,
    main as daily_runner_main,
    write_daily_trend,
)
from daily_update import _reinstall_sut_in_venv, update_repositories  # noqa: E402
from suite_config import load_suite_config  # noqa: E402


def _write_report(
    run_dir: Path,
    *,
    run_date: str,
    score: float,
    passed: bool,
    diag_code: str,
    completion_reason: str = "",
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    subject = {
        "subject_id": "agent_memory",
        "subject_name": "Agent Memory",
        "subject_type": "agent_memory",
        "commit": "abc12345",
        "run_date": run_date,
        "selection": {"selection_key": "daily-422"},
    }
    if completion_reason:
        subject["completion_reason"] = completion_reason
    doc = {
        "schema_version": 1,
        "generated_at": f"{run_date}T08:00:00+08:00",
        "1_test_subject": subject,
        "2_config_group": {
            "config_group": "baseline_top50",
            "primary_cutoff": 50,
            "cutoffs": [50],
        },
        "3_question_results_and_accuracy": {
            "primary_cutoff": 50,
            "overall_accuracy": {
                "planned_questions": 1,
                "succeeded_questions": 1,
                "overall_mean_score_percent": round(score * 100.0, 2),
                "binary_accuracy_percent": round(score * 100.0, 2),
            },
            "failure_diagnosis_summary": {
                "evidence_recall_at_k_percent": 100.0 if passed else 0.0,
                "by_category": [] if passed else [{"code": diag_code, "count": 1}],
            },
            "questions": [
                {
                    "source_id": "locomo_refined",
                    "query_id": "q1",
                    "top_k": 50,
                    "status": "succeeded",
                    "score": score,
                    "passed": passed,
                    "canonical_family": "single_fact_recall",
                    "question": "What fruit?",
                    "reference_answers": ["peach"],
                    "model_answer": "peach" if passed else "mango",
                    "diagnosis": {"code": diag_code, "label": diag_code},
                    "evidence_check": {"gold_total": 1, "retrieved_hits": 1 if passed else 0},
                }
            ],
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {
                "all_llm": {"total_tokens": 500},
                "all_embedding": {"total_tokens": 100},
            }
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {"hit_rate_percent": 50.0},
            "embedding_cache": {"item_hit_rate_percent": 100.0},
        },
    }
    (run_dir / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")


def _init_git_repo(repo_dir: Path, *, branch: str = "master") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()


class DailyDiffCliAndUpdateResilienceTests(unittest.TestCase):
    def test_cli_diff_bad_env_threshold_trend_html_and_post_run_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports_root = root / "reports"
            base_dir = reports_root / "2026-12-01" / "agent_memory__baseline_top50"
            head_dir = reports_root / "2026-12-02" / "agent_memory__baseline_top50"
            _write_report(base_dir, run_date="2026-12-01", score=1.0, passed=True, diag_code="passed")
            _write_report(
                head_dir,
                run_date="2026-12-02",
                score=0.0,
                passed=False,
                diag_code="retrieval_miss",
                completion_reason="time_boxed",
            )

            # Corrupt env var must never crash CLI startup
            prev_env = os.environ.get("DAILY_REGRESSION_DROP_THRESHOLD_PCT")
            try:
                os.environ["DAILY_REGRESSION_DROP_THRESHOLD_PCT"] = "not-a-float"
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = daily_runner_main(
                        [
                            "diff",
                            "--base",
                            str(base_dir),
                            "--head",
                            str(head_dir),
                            "--out",
                            str(root / "cli-diff"),
                            "--fail-on-regression",
                        ]
                    )
                self.assertEqual(rc, 4)
                parsed = json.loads(buf.getvalue())
                self.assertFalse(parsed["regression_gate"]["passed"])
                self.assertTrue((root / "cli-diff" / "daily-diff.html").is_file())

                # Non-matching cutoff also fails closed with exit 4
                buf_empty = io.StringIO()
                with contextlib.redirect_stdout(buf_empty):
                    rc_empty = daily_runner_main(
                        [
                            "diff",
                            "--base",
                            str(base_dir),
                            "--head",
                            str(head_dir),
                            "--cutoff",
                            "200",
                            "--fail-on-regression",
                        ]
                    )
                self.assertEqual(rc_empty, 4)
            finally:
                if prev_env is None:
                    os.environ.pop("DAILY_REGRESSION_DROP_THRESHOLD_PCT", None)
                else:
                    os.environ["DAILY_REGRESSION_DROP_THRESHOLD_PCT"] = prev_env

            trend = build_daily_trend(reports_root)
            self.assertEqual(trend["report_count"], 2)
            self.assertEqual(trend["rows"][1]["completion_reason"], "time_boxed")
            self.assertEqual(trend["rows"][1]["evidence_recall_at_k_percent"], 0.0)
            self.assertEqual(trend["rows"][1]["failure_diagnosis_counts"], {"retrieval_miss": 1})

            trend_paths = write_daily_trend(reports_root)
            html_path = Path(trend_paths["html_path"])
            self.assertTrue(html_path.is_file())
            self.assertEqual(stat.S_IMODE(html_path.stat().st_mode), 0o644)

            # Corrupt a row in daily-trend.json and verify post-run regression check stays resilient
            trend_doc = json.loads((reports_root / "daily-trend.json").read_text(encoding="utf-8"))
            trend_doc["rows"].insert(
                0,
                {
                    "run_dir": "2026-11-30/corrupt",
                    "subject_id": "agent_memory",
                    "config_group": "baseline_top50",
                    "selection_key": "daily-422",
                    "succeeded_questions": "bad-int",
                    "run_date": "2026-11-30",
                },
            )
            (reports_root / "daily-trend.json").write_text(json.dumps(trend_doc), encoding="utf-8")
            alerts = _evaluate_post_run_regressions(
                reports_root,
                reports_root / "2026-12-02",
                [
                    {
                        "target_id": "agent_memory__baseline_top50",
                        "output_dir": "agent_memory__baseline_top50",
                        "report_json": "agent_memory__baseline_top50/daily_eval_report.json",
                    }
                ],
            )
            self.assertEqual(len(alerts), 1)
            self.assertTrue((head_dir / "regression-diff.html").is_file())

    def test_daily_update_non_sut_fetch_degradation_and_fail_closed_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            kit_dir = root / "kit"
            sut_dir = root / "work" / "sut"
            reports_root = root / "reports"
            kit_sha = _init_git_repo(kit_dir, branch="master")
            sut_sha = _init_git_repo(sut_dir, branch="mem2.0")

            suite = load_suite_config(MINI8_DIR / "daily_suite.yml")

            def _make_runner(*, fail_kit_fetch: bool = False, fail_sut_fetch: bool = False):
                def _run(cmd):
                    cmd_list = list(cmd)
                    if "fetch" in cmd_list:
                        repo = Path(cmd_list[2])
                        if repo == kit_dir and fail_kit_fetch:
                            return subprocess.CompletedProcess(
                                cmd_list,
                                128,
                                "",
                                "fatal: unable to access 'https://github.com/xy3pe/mem_test_kit.git/': Failed to connect to github.com port 443",
                            )
                        if repo == sut_dir and fail_sut_fetch:
                            return subprocess.CompletedProcess(
                                cmd_list, 128, "", "fatal: unable to access gitcode"
                            )
                        return subprocess.CompletedProcess(cmd_list, 0, "", "")
                    if "rev-parse" in cmd_list and "--verify" in cmd_list:
                        return subprocess.CompletedProcess(cmd_list, 0, "ok\n", "")
                    if "rev-parse" in cmd_list and any(arg.startswith("origin/") for arg in cmd_list):
                        repo = Path(cmd_list[2])
                        sha = kit_sha if repo == kit_dir else sut_sha
                        return subprocess.CompletedProcess(cmd_list, 0, sha + "\n", "")
                    return subprocess.run(cmd_list, capture_output=True, text=True, check=False)

                return _run

            # 1. With allow_stale_non_sut=True, kit GitHub timeout degrades cleanly while SUT succeeds
            res_degraded = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=False,
                update_kit=True,
                update_sut=True,
                update_competitors=False,
                kit_dir=kit_dir,
                sut_dir=sut_dir,
                kit_branch="master",
                sut_branch="mem2.0",
                allow_stale_non_sut=True,
                run_cmd=_make_runner(fail_kit_fetch=True),
            )
            self.assertTrue(res_degraded["ok"])
            self.assertEqual(res_degraded["errors"], [])
            self.assertEqual(res_degraded["kit"]["status"], "stale_fetch_failed")
            self.assertEqual(res_degraded["kit"]["new_sha"], kit_sha)
            self.assertEqual(len(res_degraded["warnings"]), 1)

            # 2. Deterministic fetch errors (missing ref / auth / 404) MUST NOT retry or degrade even with allow_stale_non_sut=True
            det_attempts: list[int] = []

            def _det_runner(cmd):
                cmd_list = list(cmd)
                if "fetch" in cmd_list:
                    det_attempts.append(1)
                    return subprocess.CompletedProcess(
                        cmd_list,
                        128,
                        "",
                        "fatal: couldn't find remote ref nonexistent-branch",
                    )
                return subprocess.run(cmd_list, capture_output=True, text=True, check=False)

            res_bad_ref = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=False,
                update_kit=True,
                update_sut=False,
                update_competitors=False,
                kit_dir=kit_dir,
                sut_dir=sut_dir,
                kit_branch="nonexistent-branch",
                allow_stale_non_sut=True,
                run_cmd=_det_runner,
            )
            self.assertFalse(res_bad_ref["ok"])
            self.assertEqual(len(det_attempts), 1)
            self.assertTrue(any("couldn't find remote ref" in e for e in res_bad_ref["errors"]))

            # 3. Without allow_stale_non_sut (manual strict mode), kit fetch timeout fails closed
            res_strict = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=False,
                update_kit=True,
                update_sut=True,
                update_competitors=False,
                kit_dir=kit_dir,
                sut_dir=sut_dir,
                kit_branch="master",
                sut_branch="mem2.0",
                allow_stale_non_sut=False,
                run_cmd=_make_runner(fail_kit_fetch=True),
            )
            self.assertFalse(res_strict["ok"])
            self.assertEqual(len(res_strict["errors"]), 1)

            # 3. SUT fetch failure ALWAYS fails closed even with allow_stale_non_sut=True
            res_sut_fail = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=False,
                update_kit=True,
                update_sut=True,
                update_competitors=False,
                kit_dir=kit_dir,
                sut_dir=sut_dir,
                kit_branch="master",
                sut_branch="mem2.0",
                allow_stale_non_sut=True,
                run_cmd=_make_runner(fail_sut_fetch=True),
            )
            self.assertFalse(res_sut_fail["ok"])
            self.assertTrue(any(e.startswith("sut:") for e in res_sut_fail["errors"]))

            # 4. Dirty tracked tree on kit ALWAYS fails closed even with allow_stale_non_sut=True
            (kit_dir / "README.md").write_text("dirty\n", encoding="utf-8")
            res_dirty = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=False,
                update_kit=True,
                update_sut=False,
                update_competitors=False,
                kit_dir=kit_dir,
                sut_dir=sut_dir,
                kit_branch="master",
                allow_stale_non_sut=True,
                run_cmd=_make_runner(fail_kit_fetch=True),
            )
            self.assertFalse(res_dirty["ok"])
            self.assertTrue(any("uncommitted tracked changes" in e for e in res_dirty["errors"]))

            # 5. _reinstall_sut_in_venv falls back to --offline --no-deps on transient PyPI network error
            fake_py = root / "venv" / "bin" / "python"
            fake_py.parent.mkdir(parents=True)
            fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
            calls: list[list[str]] = []

            def _fake_uv(cmd):
                c = list(cmd)
                calls.append(c)
                if "--offline" not in c:
                    return subprocess.CompletedProcess(c, 1, "", "error: Failed to fetch https://pypi.org/simple/")
                return subprocess.CompletedProcess(c, 0, "installed\n", "")

            warning = _reinstall_sut_in_venv(sut_dir, fake_py, run_cmd=_fake_uv)
            self.assertEqual(len(calls), 2)
            self.assertIn("--offline", calls[1])
            self.assertIn("--no-deps", calls[1])
            self.assertIsNotNone(warning)
            self.assertIn("--offline --no-deps", warning or "")


if __name__ == "__main__":
    unittest.main()
