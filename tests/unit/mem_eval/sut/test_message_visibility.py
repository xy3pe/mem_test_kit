"""Unit tests for question clock visibility cutoff predicates."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from mem_eval.sut.message_visibility import question_message_filter


class MessageVisibilityTests(unittest.TestCase):
    def test_cutoff_epoch_ms_matches_utc_instant(self) -> None:
        cutoff = question_message_filter("timlmembench_zh", "2026-05-02T23:14:00+08:00")
        expected_ms = int(datetime(2026, 5, 2, 15, 14, 0, tzinfo=UTC).timestamp() * 1000)
        self.assertEqual(cutoff, {"t_message": {"lte": expected_ms}})

    def test_missing_time_and_prompt_only_session_anchors(self) -> None:
        self.assertIsNone(question_message_filter("timlmembench_zh", None))
        self.assertIsNone(question_message_filter("locomo_refined", "May 01, 2026"))
        self.assertIsNone(question_message_filter("longmemeval", "2023/10/15 (Sun) 08:39"))
        self.assertIsNone(question_message_filter("longmemeval", "2023-10-15T08:39:00Z"))

    def test_naive_iso_times_use_utc_and_reject_invalid(self) -> None:
        expected = question_message_filter("timlmembench_zh", "2026-05-02T15:14:00Z")
        self.assertEqual(
            question_message_filter("timlmembench_zh", "2026-05-02T15:14:00"), expected
        )
        with self.assertRaises(ValueError):
            question_message_filter("timlmembench_zh", "yesterday")

    def test_replay_excludes_future_messages_with_jiuwen_matcher(self) -> None:
        pytest.importorskip("jiuwen_memory")
        from jiuwen_memory.common.type_def.filter import normalize
        from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit

        cutoff = question_message_filter("timlmembench_zh", "2026-05-02T23:14:00+08:00")
        expr = normalize(cutoff)
        for sent, visible in (
            ("2026-05-02T15:13:59Z", True),
            ("2026-05-02T15:14:00Z", True),
            ("2026-05-02T15:14:00.001Z", False),
            (None, False),
        ):
            with self.subTest(sent=sent):
                temporal = SimpleNamespace(
                    t_message=datetime.fromisoformat(sent) if sent else None,
                    t_valid=datetime.fromisoformat("2026-12-03T00:00:00Z"),
                )
                self.assertEqual(
                    matches_memory_unit(SimpleNamespace(temporal=temporal), expr),
                    visible,
                )


if __name__ == "__main__":
    unittest.main()
