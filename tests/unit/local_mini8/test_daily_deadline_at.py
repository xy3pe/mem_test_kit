"""Unit tests for DAILY_DEADLINE_AT / --deadline-at wall-clock cutoff in daily_runner."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

MINI8_DIR = Path(__file__).resolve().parents[3] / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

import daily_runner  # noqa: E402
from suite_config import load_suite_config  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")


class DailyDeadlineAtTests(unittest.TestCase):
    def test_resolve_deadline_at_epoch_picks_same_day_or_next_day(self) -> None:
        # Started at 00:00:05 -> ends same day at 08:00:00
        midnight = datetime(2026, 12, 4, 0, 0, 5, tzinfo=SHANGHAI).timestamp()
        dl = daily_runner.resolve_deadline_at_epoch("08:00", now_epoch=midnight, tz=SHANGHAI)
        self.assertEqual(
            datetime.fromtimestamp(dl, tz=SHANGHAI),
            datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI),
        )

        # Started at 19:30:00 -> ends next morning at 08:00:00 (12.5 hours)
        evening = datetime(2026, 12, 3, 19, 30, 0, tzinfo=SHANGHAI).timestamp()
        dl_next = daily_runner.resolve_deadline_at_epoch("08:00", now_epoch=evening, tz=SHANGHAI)
        self.assertEqual(
            datetime.fromtimestamp(dl_next, tz=SHANGHAI),
            datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI),
        )
        self.assertAlmostEqual(dl_next - evening, 12.5 * 3600.0, places=3)

        # Started exactly at 08:00:00 -> advances to next day 08:00:00 (never 0s immediate cutoff)
        exact = datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI).timestamp()
        dl_exact = daily_runner.resolve_deadline_at_epoch("08:00", now_epoch=exact, tz=SHANGHAI)
        self.assertEqual(
            datetime.fromtimestamp(dl_exact, tz=SHANGHAI),
            datetime(2026, 12, 5, 8, 0, 0, tzinfo=SHANGHAI),
        )

    def test_resolve_deadline_at_epoch_rejects_invalid_formats(self) -> None:
        now = datetime(2026, 12, 3, 19, 0, 0, tzinfo=SHANGHAI).timestamp()
        for bad in ("25:00", "08:60", "8:00", "08:00:00", "invalid", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                daily_runner.resolve_deadline_at_epoch(bad, now_epoch=now, tz=SHANGHAI)

    def test_run_daily_suite_propagates_deadline_at_and_takes_earlier_with_max_hours(self) -> None:
        suite = load_suite_config(MINI8_DIR / "daily_suite.yml", env={})
        evening = datetime(2026, 12, 3, 19, 30, 0, tzinfo=SHANGHAI).timestamp()
        expected_8am = datetime(2026, 12, 4, 8, 0, 0, tzinfo=SHANGHAI).timestamp()

        captured: list[list[str]] = []

        def fake_exec(cmd, cwd, env):  # noqa: ANN001
            captured.append(list(cmd))
            if "prepare" in cmd:
                return 0
            return 1  # fail fast after capturing run.py run CLI args

        with tempfile.TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            with mock.patch.object(daily_runner.time, "time", return_value=evening):
                daily_runner.run_daily_suite(
                    suite,
                    run_date="2026-12-03_19-30-00",
                    reports_root=reports_root,
                    target_ids=("agent_memory__baseline_top50",),
                    max_wall_hours=0,
                    deadline_at="08:00",
                    timebox_grace_seconds=300,
                    executor=fake_exec,
                )

            run_cmd = next(
                c for c in captured if any(str(x).endswith("run.py") for x in c) and "run" in c
            )
            hard_idx = run_cmd.index("--hard-deadline-epoch")
            soft_idx = run_cmd.index("--deadline-epoch")
            lim_idx = run_cmd.index("--time-limit-seconds")
            self.assertAlmostEqual(float(run_cmd[hard_idx + 1]), expected_8am, places=2)
            self.assertAlmostEqual(float(run_cmd[soft_idx + 1]), expected_8am - 300.0, places=2)
            self.assertAlmostEqual(float(run_cmd[lim_idx + 1]), 12.5 * 3600.0, places=1)

            # When both max_wall_hours (4h) and deadline_at (12.5h away) are set, the earlier (4h) wins
            captured.clear()
            with mock.patch.object(daily_runner.time, "time", return_value=evening):
                daily_runner.run_daily_suite(
                    suite,
                    run_date="2026-12-03_19-30-01",
                    reports_root=reports_root,
                    target_ids=("agent_memory__baseline_top50",),
                    max_wall_hours=4.0,
                    deadline_at="08:00",
                    timebox_grace_seconds=300,
                    executor=fake_exec,
                )
            run_cmd2 = next(
                c for c in captured if any(str(x).endswith("run.py") for x in c) and "run" in c
            )
            self.assertAlmostEqual(
                float(run_cmd2[run_cmd2.index("--hard-deadline-epoch") + 1]),
                evening + 4.0 * 3600.0,
                places=2,
            )


if __name__ == "__main__":
    unittest.main()
