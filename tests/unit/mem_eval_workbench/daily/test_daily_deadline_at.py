"""Unit tests for wall-clock deadline cutoff (``deadline_at``) in ``daily.runner``."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from mem_eval_workbench.daily import runner
from mem_eval_workbench.daily.suite_config import load_suite_config

SHANGHAI = ZoneInfo("Asia/Shanghai")


class DailyDeadlineAtTests(unittest.TestCase):
    """Tests for ``resolve_deadline_at_epoch`` and ``run_daily_suite`` deadline propagation."""

    def test_resolve_deadline_at_epoch_picks_same_day_or_next_day(self) -> None:
        midnight = datetime(2026, 12, 4, 0, 0, 5, tzinfo=SHANGHAI).timestamp()
        dl = runner.resolve_deadline_at_epoch("08:00", now_epoch=midnight, tz=SHANGHAI)
        self.assertEqual(
            datetime.fromtimestamp(dl, tz=SHANGHAI),
            datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI),
        )

        evening = datetime(2026, 12, 3, 19, 30, 0, tzinfo=SHANGHAI).timestamp()
        dl_next = runner.resolve_deadline_at_epoch("08:00", now_epoch=evening, tz=SHANGHAI)
        self.assertEqual(
            datetime.fromtimestamp(dl_next, tz=SHANGHAI),
            datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI),
        )
        self.assertAlmostEqual(dl_next - evening, 12.5 * 3600.0, places=3)

        exact = datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI).timestamp()
        dl_exact = runner.resolve_deadline_at_epoch("08:00", now_epoch=exact, tz=SHANGHAI)
        self.assertEqual(
            datetime.fromtimestamp(dl_exact, tz=SHANGHAI),
            datetime(2026, 12, 5, 8, 0, 0, tzinfo=SHANGHAI),
        )

    def test_resolve_deadline_at_epoch_rejects_invalid_formats(self) -> None:
        now = datetime(2026, 12, 3, 19, 0, 0, tzinfo=SHANGHAI).timestamp()
        for bad in ("25:00", "08:60", "8:00", "08:00:00", "invalid", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                runner.resolve_deadline_at_epoch(bad, now_epoch=now, tz=SHANGHAI)

    def test_run_daily_suite_propagates_deadline_at_and_takes_earlier_with_max_hours(self) -> None:
        suite = load_suite_config(env={})
        evening = datetime(2026, 12, 3, 19, 30, 0, tzinfo=SHANGHAI).timestamp()
        expected_8am = datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI).timestamp()
        captured: list[list[str]] = []

        def fake_exec(cmd: list[str], cwd: Path, env: dict[str, str]) -> int:
            _ = cwd, env
            captured.append(list(cmd))
            if "prepare" in cmd:
                return 0
            return 1

        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            with mock.patch.object(runner.time, "time", return_value=evening):
                runner.run_daily_suite(
                    suite,
                    options=runner.DailyRunOptions(
                        run_date="2026-12-03_19-30-00",
                        reports_root=reports_root,
                        target_ids=("agent_memory__baseline_top50",),
                        max_wall_hours=0.0,
                        deadline_at="08:00",
                        timebox_grace_seconds=300.0,
                        executor=fake_exec,
                    ),
                )

            run_cmd = next(
                c for c in captured if "mem_eval_workbench.daily.run_target" in c and "run" in c
            )
            hard_idx = run_cmd.index("--hard-deadline-epoch")
            soft_idx = run_cmd.index("--deadline-epoch")
            lim_idx = run_cmd.index("--time-limit-seconds")
            self.assertAlmostEqual(float(run_cmd[hard_idx + 1]), expected_8am, places=2)
            self.assertAlmostEqual(float(run_cmd[soft_idx + 1]), expected_8am - 300.0, places=2)
            self.assertAlmostEqual(float(run_cmd[lim_idx + 1]), 12.5 * 3600.0, places=1)

            captured.clear()
            with mock.patch.object(runner.time, "time", return_value=evening):
                runner.run_daily_suite(
                    suite,
                    options=runner.DailyRunOptions(
                        run_date="2026-12-03_19-30-01",
                        reports_root=reports_root,
                        target_ids=("agent_memory__baseline_top50",),
                        max_wall_hours=4.0,
                        deadline_at="08:00",
                        timebox_grace_seconds=300.0,
                        executor=fake_exec,
                    ),
                )
            run_cmd2 = next(
                c for c in captured if "mem_eval_workbench.daily.run_target" in c and "run" in c
            )
            self.assertAlmostEqual(
                float(run_cmd2[run_cmd2.index("--hard-deadline-epoch") + 1]),
                evening + 4.0 * 3600.0,
                places=2,
            )


if __name__ == "__main__":
    unittest.main()
