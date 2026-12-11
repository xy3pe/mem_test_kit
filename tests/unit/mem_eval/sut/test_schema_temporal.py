"""Unit tests for schema-temporal query extension routing."""

from __future__ import annotations

import unittest

import pytest

from mem_eval.sut.schema_temporal import method_query_extensions, temporal_extensions


class SchemaTemporalRoutingTests(unittest.TestCase):
    def test_temporal_question_text(self) -> None:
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

    def test_regular_or_disabled_search(self) -> None:
        self.assertEqual(temporal_extensions("What is Ada's favorite color?", enabled=True), {})
        self.assertEqual(temporal_extensions("When did Ada move?", enabled=False), {})
        self.assertEqual(temporal_extensions("When did Ada move?", enabled=False, force=True), {})

    def test_invalid_mode_or_undated_policy_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            temporal_extensions("When?", enabled=True, settings={"evaluation_temporal_mode": "bad"})
        with self.assertRaises(ValueError):
            temporal_extensions(
                "When?",
                enabled=True,
                settings={"evaluation_include_undated": "bad"},
            )

    def test_method_query_extensions_propagates_retrieval_pipeline(self) -> None:
        result = method_query_extensions(
            "When did Ada move?",
            {
                "schema_temporal_enabled": True,
                "evaluation_retrieval_pipeline": "hybrid-v2",
            },
        )
        self.assertEqual(result["retrieval_pipeline"], "hybrid-v2")
        self.assertEqual(result["schema_temporal"]["mode"], "history")

    def test_forced_temporal_modes_with_schema_time_extractor(self) -> None:
        pytest.importorskip("jiuwen_memory")
        opts = {"evaluation_temporal_mode": "latest", "evaluation_include_undated": "exclude"}
        self.assertEqual(
            temporal_extensions("A regular question", enabled=True, settings=opts),
            {"schema_temporal": {"mode": "latest", "include_undated": False}},
        )
        self.assertEqual(
            temporal_extensions("What is Ada's favorite color?", enabled=True, force=True),
            {"schema_temporal": {"mode": "history", "include_undated": True}},
        )
        value = temporal_extensions("Where did Ada live in 2023?", enabled=True, force=True)
        self.assertEqual(
            value,
            {
                "schema_temporal": {
                    "mode": "range",
                    "event_precision": "year",
                    "include_undated": False,
                    "event_from": "2023-01-01T00:00:00+00:00",
                    "event_to": "2024-01-01T00:00:00+00:00",
                }
            },
        )


if __name__ == "__main__":
    unittest.main()
