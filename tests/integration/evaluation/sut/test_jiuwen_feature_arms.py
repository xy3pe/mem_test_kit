import json
import re
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from jiuwen_memory.common.type_def import Context, Scope
from jiuwen_memory.config.config import Config
from jiuwen_memory.config.defaults import default_context
from jiuwen_memory.common.tokenizer.base import TokenizerProducer
from jiuwen_memory.common.embedder.base import EmbedderProducer
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.feature_extractor.base import FeatureExtractorProducer
from jiuwen_memory.retrieval.query_parser import QueryParserProducer
from jiuwen_memory.retrieval.types import DisclosureLevel, RetrievalQuery

from template.evaluation.control.jiuwen_config import load_jiuwen_config, prepare_jiuwen_arms
from template.evaluation.sut.harness import SUTAdapter
from template.evaluation.sut.schema_temporal import temporal_extensions


class JiuwenFeatureArmTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        schema = self.root / "source.json"
        schema.write_text(
            '[{"entity_type":"person","entity_description":"A person",'
            '"static_property":{"name":"Name"},"dynamic_property":{'
            '"default_property":{"type":"string","desc":"A complete fact"}}}]',
            encoding="utf-8",
        )
        prepare_jiuwen_arms(Path("template/evaluation/configs/longmemeval_0804.yml"), schema, self.root)

    def test_native_rewriter_feeds_keyword_and_vector_retrieval(self):
        question = "Where did she move?"
        rewritten = "Where did Ada move?"
        for arm in ("jiuwen-st", "jiuwen-st-rewrite", "jiuwen-raw"):
            config, _, _ = load_jiuwen_config(self.root / f"{arm}.yml")
            ctx = default_context().merged(config.context())
            tokenizer = Mock()
            tokenizer.tokenize.return_value = ["Ada", "move"]
            embedder = Mock()
            embedder.embed_query.return_value = [1.0]
            llm = Mock()
            llm.chat.return_value = '{"rewritten":"Where did Ada move?"}'
            features = Mock()
            features.extract.return_value = Mock(entities=[], keywords=[])
            TokenizerProducer.put("default", tokenizer, ctx=ctx)
            EmbedderProducer.put("default", embedder, ctx=ctx)
            LlmProducer.put("rewrite", llm, ctx=ctx)
            FeatureExtractorProducer.put("default", features, ctx=ctx)
            parser = QueryParserProducer.build_named("default", ctx)
            parsed = parser.parse(RetrievalQuery(text=question))
            expected = rewritten if arm.endswith("-rewrite") else question
            with self.subTest(arm=arm):
                self.assertEqual(parsed.rewritten, expected)
                tokenizer.tokenize.assert_called_once_with(expected)
                embedder.embed_query.assert_called_once_with(expected)
                self.assertEqual(llm.chat.call_count, int(arm.endswith("-rewrite")))
                self.assertEqual(parsed.rewrite_status, "used" if arm.endswith("-rewrite") else "off")

    def _local_memory(self, arm):
        _, memory, _ = load_jiuwen_config(self.root / f"{arm}.yml")
        memory = deepcopy(memory)
        memory["globals"].update(llm_model="fixture", llm_base_url="http://invalid", llm_api_key="fixture")
        memory["embedder"] = {"default": {"target": "hashing"}}
        memory["kv_store"] = {"default": {"target": "memory"}}
        memory["fulltext_store"] = {"default": {"target": "memory"}}
        memory["vector_store"] = {"default": {"target": "memory"}}
        return memory

    def test_native_public_add_raw_keeps_content_and_bypasses_evolver_and_llm(self):
        memory = self._local_memory("jiuwen-raw")
        # Every backend and model is process-local; public Add and the native
        # engine dispatch remain real.
        with patch("httpx.post", side_effect=AssertionError("raw called LLM")):
            adapter = SUTAdapter(config=Config.from_dict(memory))
            self.addCleanup(adapter.api.close)
            evolver = adapter.api._engine._evolver
            with patch.object(evolver, "evolve", side_effect=AssertionError("raw called extraction")):
                units = adapter.add(
                    "Ada moved to Paris.", Scope(org="eval", user="h1"),
                    tags=["s1"], occurred_at=None, metadata={"infer": False},
                )
            self.assertTrue(units)
            self.assertEqual("".join(unit.content for unit in units), "Ada moved to Paris.")
            self.assertTrue(all(unit.system_metadata["infer"] is False for unit in units))

    def test_native_schema_add_and_temporal_search_return_property_view(self):
        memory = self._local_memory("jiuwen-st")
        fact = "Ada moved to Paris on 2024-01-03."
        scope = Scope(org="eval", user="h1")

        def schema_reply(messages, **_options):
            ids = re.findall(r"unit_id=([^]\r\n]+)", messages[-1].content)
            self.assertTrue(ids)
            return json.dumps({"entities": [{
                "entity_type": "person", "name": "Ada",
                "properties": [{"property_name": "default_property", "value": fact,
                                "time": "2024-01-03", "source_unit_ids": ids}],
            }]})

        adapter = SUTAdapter(config=Config.from_dict(memory))
        self.addCleanup(adapter.api.close)
        with patch.object(
            adapter.api._engine._evolver._extractor._llm, "chat", side_effect=schema_reply,
        ) as model:
            units = adapter.add(
                fact, scope, tags=["s1"], occurred_at=datetime(2024, 1, 3, tzinfo=timezone.utc),
                metadata={"infer": memory["globals"]["add_infer"]},
            )
            properties = [u for u in units if u.system_metadata.get("extraction_mode") == "schema"]
            self.assertEqual([u.content for u in properties], [fact])
            model.assert_called_once()
            question = "When did Ada move to Paris?"
            result = adapter.search(
                question, Context(scope=scope, extensions=temporal_extensions(question, enabled=True)),
                top_k=10, disclosure=DisclosureLevel.L2, query_id="q1", sample_id="h1",
                filters=None, as_of=None,
            ).result
            view = [item for item in result.items if (item.system_metadata or {}).get("retrieval_view") == "schema_temporal_entity"]
            self.assertTrue(any(fact in item.content for item in view))
            model.assert_called_once()


if __name__ == "__main__":
    unittest.main()
