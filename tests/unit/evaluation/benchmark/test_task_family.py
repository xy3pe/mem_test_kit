import unittest

from template.evaluation.benchmark.task_family import DEFAULT_TASK_FAMILY_MAP
from template.evaluation.contracts.benchmark import TaskFamily


class TaskFamilyMapTests(unittest.TestCase):
    def test_persona_precedence(self):
        self.assertEqual(
            DEFAULT_TASK_FAMILY_MAP.map(
                "personamem",
                "sensitive_info",
                {"sensitive_info": True, "who": "others"},
            ).family,
            TaskFamily.SENSITIVE_PROTECTION,
        )
        self.assertEqual(
            DEFAULT_TASK_FAMILY_MAP.map(
                "personamem", "ask_to_forget", {"who": "others"}
            ).family,
            TaskFamily.FORGET_COMPLIANCE,
        )
        self.assertEqual(
            DEFAULT_TASK_FAMILY_MAP.map(
                "personamem", "neutral_preferences", {"who": "others"}
            ).family,
            TaskFamily.OWNERSHIP_ATTRIBUTION,
        )
        self.assertEqual(
            DEFAULT_TASK_FAMILY_MAP.map(
                "personamem", "neutral_preferences", {"who": "self"}
            ).family,
            TaskFamily.PREFERENCE_PERSONALIZATION,
        )

    def test_abstention_and_beam_mapping(self):
        self.assertEqual(
            DEFAULT_TASK_FAMILY_MAP.map(
                "longmemeval", "knowledge-update", {"abstention": True}
            ).family,
            TaskFamily.ABSTENTION,
        )
        self.assertEqual(
            DEFAULT_TASK_FAMILY_MAP.map("beam", "event_ordering").family,
            TaskFamily.TEMPORAL_REASONING,
        )

    def test_mapping_hash_and_rule_are_stable(self):
        first = DEFAULT_TASK_FAMILY_MAP.map("locomo_refined", "2")
        second = DEFAULT_TASK_FAMILY_MAP.map("locomo_refined", "2")
        self.assertEqual(first, second)
        self.assertEqual(first.rule_id, "locomo-category-2")
        self.assertEqual(len(DEFAULT_TASK_FAMILY_MAP.sha256), 64)


if __name__ == "__main__":
    unittest.main()
