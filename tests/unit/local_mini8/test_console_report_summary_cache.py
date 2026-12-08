"""Regression tests for shared persistent daily report summary cache and symlink deduplication."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for entry in (str(ROOT / "template"), str(ROOT / "local-mini8")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import console as mini8_console
from evaluation.control import daily_trigger


def _sample_report(score: float = 88.5) -> dict:
    return {
        "1_test_subject": {
            "subject_id": "agent_memory",
            "subject_name": "Agent Memory",
            "commit": "abc123456789",
            "selection": {"selection_key": "daily-422"},
        },
        "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
        "3_question_results_and_accuracy": {
            "overall_accuracy": {
                "planned_questions": 422,
                "succeeded_questions": 422,
                "overall_mean_score_percent": score,
            },
            "primary_cutoff": 50,
            "questions": [{"id": f"q{i}", "payload": "x" * 200} for i in range(50)],
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": {"all_llm": {"total_tokens": 12345}},
        },
        "5_question_duration_by_stage": {
            "latency_profile": {"retrieval": {"net_ms": {"p50": 120.0}}},
        },
        "6_cache_hit_rate_stats": {
            "llm_cache": {"hits": 100, "lookups": 100, "hit_rate_percent": 100.0},
        },
    }


class ConsoleReportSummaryCacheTests(unittest.TestCase):
    def test_persistent_disk_summary_cache_eliminates_cold_reparse_and_dedups_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports_root = root / "reports"
            run_dir = reports_root / "2026-12-08_11-58-50" / "agent_memory__baseline_top50"
            run_dir.mkdir(parents=True)
            report_path = run_dir / "daily_eval_report.json"
            report_path.write_text(json.dumps(_sample_report(88.5)), encoding="utf-8")

            # Bridged task symlink pointing to the same report directory.
            task_folder = root / "tasks" / ("a" * 32)
            task_folder.mkdir(parents=True)
            (task_folder / "run").symlink_to(run_dir)

            daily_trigger._read_daily_report_summary_cached.cache_clear()
            mini8_console._parse_daily_report_entry.cache_clear()
            mini8_console._read_task_report_match_key.cache_clear()

            # First read parses full JSON once and persists compact summary cache.
            orig_read = daily_trigger._read_json_safe
            report_reads = 0

            def _counting_read(path: Path):
                nonlocal report_reads
                if path.name == "daily_eval_report.json":
                    report_reads += 1
                return orig_read(path)

            with mock.patch.object(daily_trigger, "_read_json_safe", side_effect=_counting_read):
                summary = daily_trigger.read_daily_report_summary(report_path)
                self.assertEqual(summary["3_question_results_and_accuracy"]["overall_accuracy"]["overall_mean_score_percent"], 88.5)
                self.assertNotIn("questions", summary["3_question_results_and_accuracy"])

                # Both catalog entry and symlinked task match key reuse the exact same cache (0 extra reads).
                st = report_path.stat()
                entry = mini8_console._parse_daily_report_entry(
                    str(report_path), "2026-12-08_11-58-50", "agent_memory__baseline_top50", st.st_mtime_ns, st.st_size
                )
                self.assertIsNotNone(entry)
                self.assertEqual(entry["score"], 88.5)

                symlink_report = (task_folder / "run" / "daily_eval_report.json").resolve()
                match_key = mini8_console._read_task_report_match_key(str(symlink_report), st.st_mtime_ns, st.st_size)
                self.assertEqual(match_key, ("agent_memory", "daily-422", 50))
                self.assertEqual(report_reads, 1)

            cache_file = reports_root / daily_trigger._REPORT_SUMMARY_CACHE_FILENAME
            self.assertTrue(cache_file.is_file())

            # Simulate full server restart (all in-memory caches cleared): disk summary cache hits with 0 full-JSON reads!
            daily_trigger._read_daily_report_summary_cached.cache_clear()
            daily_trigger._REPORT_SUMMARY_DISK_CACHE.clear()
            mini8_console._parse_daily_report_entry.cache_clear()
            mini8_console._read_task_report_match_key.cache_clear()

            report_reads = 0
            with mock.patch.object(daily_trigger, "_read_json_safe", side_effect=_counting_read):
                cold_summary = daily_trigger.read_daily_report_summary(task_folder / "run" / "daily_eval_report.json")
                self.assertEqual(
                    cold_summary["3_question_results_and_accuracy"]["overall_accuracy"]["overall_mean_score_percent"],
                    88.5,
                )
                self.assertEqual(report_reads, 0)

            # Mutating the report file invalidates by (mtime_ns, size) and reparses fresh data.
            report_path.write_text(json.dumps(_sample_report(91.25)), encoding="utf-8")
            refreshed = daily_trigger.read_daily_report_summary(report_path)
            self.assertEqual(
                refreshed["3_question_results_and_accuracy"]["overall_accuracy"]["overall_mean_score_percent"],
                91.25,
            )


if __name__ == "__main__":
    unittest.main()
