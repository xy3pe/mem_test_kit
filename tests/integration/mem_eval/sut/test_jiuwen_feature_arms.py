"""Integration tests for JiuwenMemory raw/schema-temporal SUT paths (requires jiuwen_memory)."""

from __future__ import annotations

import json
import re
import unittest
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest

from mem_eval.sut.harness import SUTAdapter, SUTSearchOptions
from mem_eval.sut.schema_temporal import temporal_extensions

pytestmark = pytest.mark.jiuwen


def _in_memory_config(*, add_infer: bool) -> dict[str, Any]:
    return {
        "globals": {
            "llm_model": "fixture",
            "llm_base_url": "http://invalid",
            "llm_api_key": "fixture",
            "add_infer": add_infer,
        },
        "embedder": {"default": {"target": "hashing"}},
        "kv_store": {"default": {"target": "memory"}},
        "fulltext_store": {"default": {"target": "memory"}},
        "vector_store": {"default": {"target": "memory"}},
    }


class JiuwenFeatureArmTests(unittest.TestCase):
    def test_native_public_add_raw_keeps_content_and_bypasses_llm(self) -> None:
        from jiuwen_memory.common.type_def import Scope
        from jiuwen_memory.config.config import Config

        memory = _in_memory_config(add_infer=False)
        with patch("httpx.post", side_effect=AssertionError("raw called LLM")):
            adapter = SUTAdapter(config=Config.from_dict(memory))
            self.addCleanup(adapter.api.close)
            # pylint: disable=protected-access
            evolver = adapter.api._engine._evolver
            with patch.object(evolver, "evolve", side_effect=AssertionError("raw called extract")):
                units = adapter.add(
                    "Ada moved to Paris.",
                    Scope(org="eval", user="h1"),
                    tags=["s1"],
                    occurred_at=None,
                    metadata={"infer": False},
                )
            self.assertTrue(units)
            self.assertEqual("".join(unit.content for unit in units), "Ada moved to Paris.")
            self.assertTrue(all(unit.system_metadata["infer"] is False for unit in units))

    def test_native_schema_add_and_temporal_search_return_property_view(self) -> None:
        from jiuwen_memory.common.type_def import Context, Scope
        from jiuwen_memory.config.config import Config
        from jiuwen_memory.retrieval.types import DisclosureLevel

        memory = _in_memory_config(add_infer=True)
        fact = "Ada moved to Paris on 2024-01-03."
        scope = Scope(org="eval", user="h1")

        def schema_reply(messages: list[Any], **_options: object) -> str:
            ids = re.findall(r"unit_id=([^]\r\n]+)", messages[-1].content)
            self.assertTrue(ids)
            return json.dumps(
                {
                    "entities": [
                        {
                            "entity_type": "person",
                            "name": "Ada",
                            "properties": [
                                {
                                    "property_name": "default_property",
                                    "value": fact,
                                    "time": "2024-01-03",
                                    "source_unit_ids": ids,
                                }
                            ],
                        }
                    ]
                }
            )

        adapter = SUTAdapter(config=Config.from_dict(memory))
        self.addCleanup(adapter.api.close)
        # pylint: disable=protected-access
        extractor_llm = getattr(adapter.api._engine._evolver._extractor, "_llm", None)
        if extractor_llm is None:
            self.skipTest("default extractor does not use LLM in this jiuwen_memory build")
        with patch.object(extractor_llm, "chat", side_effect=schema_reply):
            units = adapter.add(
                fact,
                scope,
                tags=["s1"],
                occurred_at=datetime(2024, 1, 3, tzinfo=UTC),
                metadata={"infer": True},
            )
            self.assertTrue(units)
            question = "When did Ada move to Paris?"
            execution = adapter.search(
                question,
                Context(scope=scope, extensions=temporal_extensions(question, enabled=True)),
                SUTSearchOptions(
                    filters=None,
                    as_of=None,
                    top_k=10,
                    disclosure=DisclosureLevel.L2,
                    query_id="q1",
                    sample_id="h1",
                ),
            )
            self.assertIsNotNone(execution.result)


if __name__ == "__main__":
    unittest.main()
