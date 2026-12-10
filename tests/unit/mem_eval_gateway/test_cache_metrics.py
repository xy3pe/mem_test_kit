"""Unit tests for CacheMetrics."""

from __future__ import annotations

import unittest

from mem_eval_gateway.cache import CacheMetrics


class CacheMetricsTests(unittest.TestCase):
    def test_required_completeness_waits_for_balanced_durable_writes(self) -> None:
        metrics = CacheMetrics()
        metrics.lookup(hit=False, elapsed_ms=1.5)
        metrics.write_candidate()

        pending = metrics.snapshot(pending_writes=1, mode="read-write-required")
        self.assertFalse(pending["complete"])
        self.assertEqual(pending["misses"], 1)
        self.assertEqual(pending["write_eligible"], 1)

        metrics.write_result("inserted")
        complete = metrics.snapshot(pending_writes=0, mode="read-write-required")
        self.assertTrue(complete["complete"])
        self.assertTrue(complete["balanced"])
        self.assertEqual(complete["lookup_avg_ms"], 1.5)

    def test_drop_error_and_read_error_block_required_completeness(self) -> None:
        for recorder in ("drop", "error", "read"):
            with self.subTest(recorder=recorder):
                metrics = CacheMetrics()
                metrics.write_candidate()
                if recorder == "drop":
                    metrics.drop_write()
                elif recorder == "error":
                    metrics.write_error()
                else:
                    metrics.read_error()
                    metrics.write_result("inserted")
                snapshot = metrics.snapshot(
                    pending_writes=0,
                    mode="read-write-required",
                )
                self.assertFalse(snapshot["complete"])

    def test_non_required_mode_reports_same_health_without_changing_identity(self) -> None:
        metrics = CacheMetrics()
        snapshot = metrics.snapshot(pending_writes=0, mode="read-write")
        self.assertEqual(snapshot["mode"], "read-write")
        self.assertFalse(snapshot["required"])
        self.assertTrue(snapshot["complete"])


if __name__ == "__main__":
    unittest.main()
