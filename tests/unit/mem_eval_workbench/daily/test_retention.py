"""Unit tests for daily retention, worker log pruning, disk watermark, and orphan reaping."""

from __future__ import annotations

import json
import os
import shutil
import signal
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from mem_eval_workbench.daily.retention import (
    PRUNED_MANIFEST_NAME,
    REPORT_HTML_NAME,
    REPORT_JSON_NAME,
    REPORT_MD_NAME,
    check_disk_watermark,
    prune_canonical_worker_logs,
    prune_reports_root,
    reap_orphan_processes,
)

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _write_valid_report(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 1,
        "1_test_subject": {"subject_id": "agent_memory"},
        "2_config_group": {"config_group": "baseline_top50"},
        "3_question_results_and_accuracy": {"overall": {}},
        "4_question_token_usage_by_stage": {"overall": {}},
        "5_question_duration_by_stage": {"overall": {}},
        "6_cache_hit_rate_stats": {"llm": {}, "embedding": {}},
    }
    (run_dir / REPORT_JSON_NAME).write_text(json.dumps(doc), encoding="utf-8")
    (run_dir / REPORT_MD_NAME).write_text("# Report\n", encoding="utf-8")
    (run_dir / REPORT_HTML_NAME).write_text("<html>report</html>\n", encoding="utf-8")


class RetentionTests(unittest.TestCase):
    """Tests for ``prune_reports_root``, ``prune_canonical_worker_logs``, disk & PID helpers."""

    def test_prune_reports_root_dry_run_vs_apply_preserves_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            old_run = root / "2026-11-20" / "agent_memory__baseline_top50"
            _write_valid_report(old_run)
            (old_run / "canonical-worker").mkdir()
            (old_run / "canonical-worker" / "worker.log").write_bytes(b"x" * 2048)
            (old_run / "scores").mkdir()
            (old_run / "scores" / "s1.json").write_text("{}", encoding="utf-8")
            (old_run / "history-1.json").write_text("{}", encoding="utf-8")
            frozen = root / "2026-11-20" / "_frozen_selection"
            frozen.mkdir(parents=True)
            (frozen / "manifest.json").write_text("{}", encoding="utf-8")

            recent_run = root / "2026-11-29" / "agent_memory__baseline_top50"
            _write_valid_report(recent_run)
            (recent_run / "scores").mkdir()
            (recent_run / "scores" / "s2.json").write_text("{}", encoding="utf-8")

            dry = prune_reports_root(root, keep_days=7, apply=False, as_of="2026-11-30")
            self.assertEqual(dry["mode"], "dry_run")
            self.assertEqual(dry["expired_dates"], ["2026-11-20"])
            self.assertEqual(dry["retained_dates"], ["2026-11-29"])
            self.assertTrue((old_run / "canonical-worker").is_dir())
            self.assertTrue(frozen.is_dir())

            applied = prune_reports_root(
                root, keep_days=7, apply=True, as_of="2026-11-30", acquire_lock=False
            )
            self.assertEqual(applied["mode"], "apply")
            self.assertEqual(applied["totals"]["runs_pruned"], 1)
            self.assertFalse((old_run / "canonical-worker").exists())
            self.assertFalse((old_run / "scores").exists())
            self.assertFalse((old_run / "history-1.json").exists())
            self.assertFalse(frozen.exists())
            self.assertTrue((old_run / REPORT_JSON_NAME).is_file())
            self.assertTrue((old_run / PRUNED_MANIFEST_NAME).is_file())
            self.assertTrue((recent_run / "scores" / "s2.json").is_file())

    def test_prune_canonical_worker_logs_respects_keep_days_and_report_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            old_reported = root / "2026-11-25" / "agent_memory__baseline_top50"
            _write_valid_report(old_reported)
            (old_reported / "canonical-worker").mkdir()
            (old_reported / "canonical-worker" / "debug.log").write_bytes(b"a" * 1024)

            old_unreported = root / "2026-11-25" / "agent_memory__incomplete"
            (old_unreported / "canonical-worker").mkdir(parents=True)
            (old_unreported / "canonical-worker" / "debug.log").write_bytes(b"b" * 1024)

            recent = root / "2026-11-29" / "agent_memory__baseline_top50"
            _write_valid_report(recent)
            (recent / "canonical-worker").mkdir()
            (recent / "canonical-worker" / "debug.log").write_bytes(b"c" * 1024)

            dry = prune_canonical_worker_logs(root, keep_days=3, apply=False, as_of="2026-11-30")
            self.assertEqual(dry["mode"], "dry_run")
            self.assertEqual(dry["reclaimed_bytes"], 1024)
            statuses = {e["path"]: e["status"] for e in dry["entries"]}
            self.assertEqual(
                statuses["2026-11-25/agent_memory__baseline_top50/canonical-worker"],
                "would_remove",
            )
            self.assertEqual(
                statuses["2026-11-25/agent_memory__incomplete/canonical-worker"],
                "skipped",
            )
            self.assertTrue((old_reported / "canonical-worker").is_dir())

            applied = prune_canonical_worker_logs(root, keep_days=3, apply=True, as_of="2026-11-30")
            self.assertEqual(applied["mode"], "apply")
            self.assertEqual(applied["reclaimed_bytes"], 1024)
            self.assertFalse((old_reported / "canonical-worker").exists())
            self.assertTrue((old_unreported / "canonical-worker").is_dir())
            self.assertTrue((recent / "canonical-worker").is_dir())

            with self.assertRaises(ValueError):
                prune_canonical_worker_logs(root, keep_days=0)

    def test_check_disk_watermark_ok_warn_block_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_child = Path(tmp) / "nested" / "not-created-yet"
            with mock.patch.object(shutil, "disk_usage", return_value=_DiskUsage(1000, 500, 500)):
                res_ok = check_disk_watermark(missing_child, warn_pct=85.0, block_pct=92.0)
            self.assertEqual(res_ok["status"], "ok")
            self.assertTrue(res_ok["allow_launch"])
            self.assertEqual(res_ok["used_pct"], 50.0)

            with mock.patch.object(shutil, "disk_usage", return_value=_DiskUsage(1000, 880, 120)):
                res_warn = check_disk_watermark(tmp, warn_pct=85.0, block_pct=92.0)
            self.assertEqual(res_warn["status"], "warn")
            self.assertTrue(res_warn["allow_launch"])

            with mock.patch.object(shutil, "disk_usage", return_value=_DiskUsage(1000, 950, 50)):
                res_block = check_disk_watermark(tmp, warn_pct=85.0, block_pct=92.0)
            self.assertEqual(res_block["status"], "block")
            self.assertFalse(res_block["allow_launch"])

            with self.assertRaises(ValueError):
                check_disk_watermark(tmp, warn_pct=92.0, block_pct=85.0)
            with self.assertRaises(ValueError):
                check_disk_watermark(tmp, warn_pct=0.0, block_pct=90.0)

    def test_reap_orphan_processes_kills_dead_owner_and_retains_live_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pids_file = Path(tmp) / "pids.json"
            pids_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "processes": [
                            {"pid": 50001, "owner_pid": 99999},
                            {"pid": 50002, "owner_pid": 60002, "pgid": 50002},
                            {"pid": 50003, "owner_pid": 99998, "pgid": 50003},
                            {"pid": 50004, "owner_pid": 99997},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            alive_pids = {50001, 50002, 60002, 50003}
            killed_pids: list[tuple[int, int]] = []
            killed_pgids: list[tuple[int, int]] = []

            def fake_kill(pid: int, sig: int) -> None:
                if sig == 0:
                    if pid not in alive_pids:
                        raise ProcessLookupError(pid)
                    return
                killed_pids.append((pid, sig))

            def fake_killpg(pgid: int, sig: int) -> None:
                killed_pgids.append((pgid, sig))

            with (
                mock.patch.object(os, "kill", side_effect=fake_kill),
                mock.patch.object(os, "killpg", side_effect=fake_killpg),
            ):
                reaped = reap_orphan_processes(pids_file)

            self.assertEqual(reaped, [50001, 50003])
            self.assertEqual(killed_pids, [(50001, signal.SIGTERM)])
            self.assertEqual(killed_pgids, [(50003, signal.SIGTERM)])
            updated = json.loads(pids_file.read_text(encoding="utf-8"))
            self.assertEqual([p["pid"] for p in updated["processes"]], [50002])

            self.assertEqual(reap_orphan_processes(Path(tmp) / "missing.json"), [])


if __name__ == "__main__":
    unittest.main()
