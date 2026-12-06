import unittest

from template.evaluation.sut.schema_temporal import temporal_extensions


class SchemaTemporalRoutingTests(unittest.TestCase):
    def test_configured_request_mode_and_undated_policy_reach_context(self):
        opts = {"evaluation_temporal_mode": "latest", "evaluation_include_undated": "exclude"}
        self.assertEqual(temporal_extensions("A regular question", enabled=True, settings=opts),
                         {"schema_temporal": {"mode": "latest", "include_undated": False}})
        self.assertEqual(temporal_extensions("A regular question", enabled=False, settings=opts), {})

    def test_forced_temporal_keeps_undated_history_for_regular_question(self):
        self.assertEqual(
            temporal_extensions("What is Ada's favorite color?", enabled=True, force=True),
            {"schema_temporal": {"mode": "history", "include_undated": True}},
        )

    def test_forced_temporal_extracts_explicit_date_window(self):
        value = temporal_extensions("Where did Ada live in 2023?", enabled=True, force=True)
        self.assertEqual(value, {"schema_temporal": {
            "mode": "range", "event_precision": "year", "include_undated": False,
            "event_from": "2023-01-01T00:00:00+00:00",
            "event_to": "2024-01-01T00:00:00+00:00",
        }})

    def test_force_does_not_override_disabled_feature(self):
        self.assertEqual(temporal_extensions("When did Ada move?", enabled=False, force=True), {})

    def test_temporal_question_text(self):
        for question in (
            "Which pair of shoes did I clean last month?",
            "When did Caroline go to the event?",
            "What happened after the move?",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    temporal_extensions(question, enabled=True),
                    {"schema_temporal": {"mode": "history", "entity_limit": 200}},
                )

    def test_regular_or_disabled_search(self):
        self.assertEqual(temporal_extensions("What is Ada's favorite color?", enabled=True), {})
        self.assertEqual(temporal_extensions("When did Ada move?", enabled=False), {})
