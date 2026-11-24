import unittest

from template.evaluation.sut.schema_temporal import temporal_extensions


class SchemaTemporalRoutingTests(unittest.TestCase):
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
