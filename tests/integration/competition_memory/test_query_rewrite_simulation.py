from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jiuwen_memory.common.type_def import ChatMessage, FeatureSet
from jiuwen_memory.retrieval.query_parser import QueryParserProducer
from jiuwen_memory.retrieval.types import RecallChannel, RetrievalQuery

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "infra/competition_query_rewrite/simple_query_parser.py"
MODULE_NAME = "jiuwen_memory.retrieval.query_parser_impl.simple_query_parser"
RAW_QUERY = "昨天 Mia 移居杭州后，她喜欢什么茶？"
REWRITTEN_QUERY = "Mia 在杭州喜欢的茶"
AS_OF = datetime(2026, 1, 15, 8, 30, tzinfo=UTC)
EXPECTED_CHANNELS = [RecallChannel.KEYWORD, RecallChannel.GRAPH, RecallChannel.VECTOR]


class _FakeLLM:
    def __init__(self, response: object) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        self.calls.append(
            {
                "messages": [(message.role, message.content) for message in messages],
                "options": options,
            }
        )
        if isinstance(self.response, BaseException):
            raise self.response
        if not isinstance(self.response, str):
            raise TypeError("fake LLM response must be a string or exception")
        return self.response


class _Tokenizer:
    def __init__(self) -> None:
        self.inputs: list[str] = []

    def tokenize(self, text: str) -> list[str]:
        self.inputs.append(text)
        return text.split()


class _Embedder:
    def __init__(self) -> None:
        self.inputs: list[str] = []

    def embed_query(self, text: str) -> list[float]:
        self.inputs.append(text)
        return [float(len(text)), 1.0]


class _FeatureExtractor:
    def __init__(self) -> None:
        self.inputs: list[str] = []

    def extract(self, text: str) -> FeatureSet:
        self.inputs.append(text)
        return FeatureSet(keywords=["杭州", "茶"], entities=[])


SimpleQueryParser = None
_ORIGINAL_MODULE = None
_MISSING = object()


def setUpModule() -> None:
    global SimpleQueryParser, _ORIGINAL_MODULE
    _ORIGINAL_MODULE = sys.modules.get(MODULE_NAME)
    spec = importlib.util.spec_from_file_location(MODULE_NAME, OVERLAY)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load overlay module: {OVERLAY}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module

    original_builder = QueryParserProducer._registry.get("simple", _MISSING)
    try:
        spec.loader.exec_module(module)
    finally:
        if original_builder is _MISSING:
            QueryParserProducer._registry.pop("simple", None)
        else:
            QueryParserProducer._registry["simple"] = original_builder
    SimpleQueryParser = module.SimpleQueryParser


def tearDownModule() -> None:
    if _ORIGINAL_MODULE is None:
        sys.modules.pop(MODULE_NAME, None)
    else:
        sys.modules[MODULE_NAME] = _ORIGINAL_MODULE


def _retrieval_query() -> RetrievalQuery:
    return RetrievalQuery(
        text=RAW_QUERY,
        filters={"user_metadata.tenant": "competition", "user_metadata.tier": "episodic"},
        as_of=AS_OF,
        extensions={
            "caller": "query-rewrite-simulation",
            "retrieval": {"fusion": "rrf", "rerank": True},
        },
    )


def _parse(query: RetrievalQuery, *, response: object, enabled: bool):
    llm = _FakeLLM(response)
    tokenizer = _Tokenizer()
    embedder = _Embedder()
    features = _FeatureExtractor()
    parser = SimpleQueryParser(
        tokenizer,
        embedder,
        llm,
        features,
        sanitize=True,
        rewrite_enabled=enabled,
    )
    return parser.parse(query), llm, tokenizer, embedder, features


def _downstream_contract(parsed) -> dict[str, object]:
    """Fields consumed by recall, filtering, fusion and rerank that rewrite must not alter."""
    return {
        "raw": parsed.raw,
        "scalar_filters": parsed.scalar_filters,
        "as_of": parsed.as_of,
        "time_from": parsed.time_from,
        "time_to": parsed.time_to,
        "channels": parsed.channels,
        "extensions": parsed.extensions,
    }


class QueryRewriteSimulationTests(unittest.TestCase):
    def test_successful_rewrite_changes_only_search_text(self) -> None:
        query = _retrieval_query()
        original_filters = deepcopy(query.filters)
        original_extensions = deepcopy(query.extensions)
        response = json.dumps(
            {
                "rewritten": REWRITTEN_QUERY,
                "filters": {"tenant": "model-controlled"},
                "as_of": "1999-01-01T00:00:00Z",
                "time_from": "1999-01-01T00:00:00Z",
                "time_to": "1999-01-02T00:00:00Z",
                "channels": ["document"],
                "extensions": {"model": "must-not-control-retrieval"},
            }
        )

        baseline, baseline_llm, baseline_tokens, baseline_embed, baseline_features = _parse(
            query, response=response, enabled=False
        )
        parsed, llm, tokens, embedder, features = _parse(
            query, response=response, enabled=True
        )

        self.assertEqual(baseline_llm.calls, [])
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(parsed.rewritten, REWRITTEN_QUERY)
        self.assertEqual(parsed.raw, RAW_QUERY)
        self.assertEqual(_downstream_contract(parsed), _downstream_contract(baseline))
        self.assertEqual(parsed.channels, EXPECTED_CHANNELS)
        self.assertIsNotNone(parsed.time_from)
        self.assertEqual(
            (parsed.time_from, parsed.time_to),
            (baseline.time_from, baseline.time_to),
        )
        self.assertEqual(parsed.scalar_filters, original_filters)
        self.assertEqual(parsed.as_of, AS_OF)
        self.assertEqual(parsed.extensions, original_extensions)

        self.assertEqual(baseline_tokens.inputs, [RAW_QUERY])
        self.assertEqual(baseline_embed.inputs, [RAW_QUERY])
        self.assertEqual(baseline_features.inputs, [RAW_QUERY])
        self.assertEqual(tokens.inputs, [REWRITTEN_QUERY])
        self.assertEqual(embedder.inputs, [REWRITTEN_QUERY])
        self.assertEqual(features.inputs, [REWRITTEN_QUERY])

        self.assertEqual(query.filters, original_filters)
        self.assertEqual(query.extensions, original_extensions)

    def test_time_window_comes_from_raw_query_even_when_rewrite_omits_time_phrase(self) -> None:
        baseline, *_ = _parse(
            _retrieval_query(),
            response='{"rewritten":"Mia 杭州 茶"}',
            enabled=False,
        )
        parsed, *_ = _parse(
            _retrieval_query(),
            response='{"rewritten":"Mia 杭州 茶"}',
            enabled=True,
        )

        self.assertNotIn("昨天", parsed.rewritten)
        self.assertIsNotNone(baseline.time_from)
        self.assertIsNotNone(parsed.time_from)
        self.assertEqual(
            (parsed.time_from, parsed.time_to),
            (baseline.time_from, baseline.time_to),
        )

    def test_llm_and_contract_failures_fall_back_without_breaking_downstream_contract(
        self,
    ) -> None:
        responses = [
            RuntimeError("HTTP 429 Too Many Requests"),
            "not valid JSON",
            "null",
            '{"rewritten":null}',
        ]

        for response in responses:
            with self.subTest(response=response):
                baseline, *_ = _parse(
                    _retrieval_query(),
                    response='{"rewritten":"unused"}',
                    enabled=False,
                )
                parsed, llm, tokenizer, embedder, features = _parse(
                    _retrieval_query(),
                    response=response,
                    enabled=True,
                )

                self.assertEqual(len(llm.calls), 1)
                self.assertEqual(parsed.rewritten, RAW_QUERY)
                self.assertEqual(parsed.raw, RAW_QUERY)
                self.assertEqual(_downstream_contract(parsed), _downstream_contract(baseline))
                self.assertEqual(parsed.channels, EXPECTED_CHANNELS)
                self.assertEqual(tokenizer.inputs, [RAW_QUERY])
                self.assertEqual(embedder.inputs, [RAW_QUERY])
                self.assertEqual(features.inputs, [RAW_QUERY])


if __name__ == "__main__":
    unittest.main()
