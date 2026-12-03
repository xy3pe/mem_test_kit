import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "template"))
from evaluation.model_access.common_call import ModelCallContext
from evaluation.sut.mcp_client import McpAdapter, model_attribution, unpack_result


class McpClientTests(unittest.TestCase):
    def test_only_correlation_fields_cross_the_transport(self):
        ctx = ModelCallContext(query_id="query", answer_session_ids=("gold",), metadata={"answer": "secret"})
        payload = model_attribution(ctx)
        self.assertEqual(payload["query_id"], "query")
        self.assertNotIn("answer_session_ids", payload)
        self.assertNotIn("metadata", payload)

    def test_native_list_and_search_text_envelopes_and_wrapped_add(self):
        success = lambda obj, blocks: SimpleNamespace(isError=False, structuredContent=obj, content=blocks)
        page = {"count": 1, "items": [{"id": "from-server"}]}
        block = SimpleNamespace(type="text", text=json.dumps(page))
        self.assertEqual(unpack_result("memory_list", success(None, [block])), page)
        self.assertEqual(unpack_result("memory_add", success({"result": page["items"]}, [])), page["items"])
        error = SimpleNamespace(isError=True, structuredContent=page, content=[SimpleNamespace(text="denied")])
        with self.assertRaisesRegex(RuntimeError, "memory_search.*denied"):
            unpack_result("memory_search", error)
        with self.assertRaises(ValueError):
            unpack_result("memory_search", success(None, []))

    def test_temporal_result_and_provenance_survive_transport(self):
        from jiuwen_memory.common.type_def import Context, Scope
        from jiuwen_memory.retrieval.types import DisclosureLevel
        sut = object.__new__(McpAdapter)
        sut.call = Mock(return_value={"items": [{"unit_id": "real-id", "content": "A"}],
                                      "schema_temporal": {"mode": "history", "entities": []}})
        outcome = sut.search("A", Context(scope=Scope(org="o", user="u")), filters=None, as_of=None,
                             top_k=7, disclosure=DisclosureLevel.L0, query_id="q", sample_id="s")
        self.assertEqual(outcome.result.items[0].unit_id, "real-id")
        self.assertEqual(outcome.result.schema_temporal.mode.value, "history")
        self.assertEqual(sut.call.call_args.args[1]["top_k"], 7)
        self.assertNotIn("hierarchy_kind", sut.call.call_args.args[1])
        self.assertIsNone(outcome.storage_recall_wall_ms)

    def test_incomplete_pagination_is_an_error(self):
        sut = object.__new__(McpAdapter)
        sut.call = Mock(return_value={"items": [], "count": 1})
        with self.assertRaisesRegex(RuntimeError, "分页"):
            sut.list_units({"org":"o","user":"u"})
