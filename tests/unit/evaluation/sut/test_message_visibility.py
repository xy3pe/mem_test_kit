import unittest
from datetime import datetime
from types import SimpleNamespace

from jiuwen_memory.common.type_def.filter import normalize
from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit

from template.evaluation.sut.message_visibility import question_message_filter


class MessageVisibilityTests(unittest.TestCase):
    def test_replay_excludes_future_messages_and_includes_cutoff_before_ranking(self):
        cutoff = question_message_filter("timlmembench_zh", "2026-05-02T23:14:00+08:00")
        expr = normalize(cutoff)
        for sent, visible in (
            ("2026-05-02T15:13:59Z", True),
            ("2026-05-02T15:14:00Z", True),
            ("2026-05-02T15:14:00.001Z", False),
            (None, False),
        ):
            with self.subTest(sent=sent):
                temporal = SimpleNamespace(t_message=datetime.fromisoformat(sent) if sent else None,
                                           t_valid=datetime.fromisoformat("2026-12-03T00:00:00Z"))
                self.assertEqual(matches_memory_unit(SimpleNamespace(temporal=temporal), expr), visible)

    def test_missing_time_and_prompt_only_session_anchors(self):
        self.assertIsNone(question_message_filter("timlmembench_zh", None))
        self.assertIsNone(question_message_filter("locomo_refined", "May 01, 2026"))
        # LongMemEval has isolated per-question haystacks whose synthetic question_date HH:MM
        # can be earlier on the same day than ground-truth answer sessions (e.g. 08:39 vs 20:50).
        self.assertIsNone(question_message_filter("longmemeval", "2023/10/15 (Sun) 08:39"))
        self.assertIsNone(question_message_filter("longmemeval", "2023-10-15T08:39:00Z"))

    def test_naive_iso_times_use_utc_and_reject_invalid(self):
        expected = question_message_filter("timlmembench_zh", "2026-05-02T15:14:00Z")
        self.assertEqual(question_message_filter("timlmembench_zh", "2026-05-02T15:14:00"), expected)
        with self.assertRaises(ValueError):
            question_message_filter("timlmembench_zh", "yesterday")
