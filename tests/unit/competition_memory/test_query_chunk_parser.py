from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.retrieval.query_parser import QueryParserProducer
from jiuwen_memory.retrieval.types import RecallChannel, RetrievalQuery

ROOT = Path(__file__).resolve().parents[3]
CHUNKER_PATH = ROOT / "infra/competition_query_chunk_fusion/query_chunker.py"
PARSER_PATH = ROOT / "infra/competition_query_chunk_fusion/simple_query_parser.py"
CHUNKER_NAME = "jiuwen_memory.retrieval.query_parser_impl.query_chunker"
PARSER_NAME = "jiuwen_memory.retrieval.query_parser_impl.simple_query_parser"

_ORIGINAL_CHUNKER = None
_ORIGINAL_PARSER = None
_MISSING = object()
SimpleQueryParser = None


def setUpModule() -> None:
    global _ORIGINAL_CHUNKER, _ORIGINAL_PARSER, SimpleQueryParser
    _ORIGINAL_CHUNKER = sys.modules.get(CHUNKER_NAME)
    _ORIGINAL_PARSER = sys.modules.get(PARSER_NAME)

    chunker_spec = importlib.util.spec_from_file_location(CHUNKER_NAME, CHUNKER_PATH)
    if chunker_spec is None or chunker_spec.loader is None:
        raise RuntimeError(f"cannot load {CHUNKER_PATH}")
    chunker_module = importlib.util.module_from_spec(chunker_spec)
    sys.modules[CHUNKER_NAME] = chunker_module
    chunker_spec.loader.exec_module(chunker_module)

    parser_spec = importlib.util.spec_from_file_location(PARSER_NAME, PARSER_PATH)
    if parser_spec is None or parser_spec.loader is None:
        raise RuntimeError(f"cannot load {PARSER_PATH}")
    parser_module = importlib.util.module_from_spec(parser_spec)
    sys.modules[PARSER_NAME] = parser_module

    original_builder = QueryParserProducer._registry.get("simple", _MISSING)
    try:
        parser_spec.loader.exec_module(parser_module)
    finally:
        if original_builder is _MISSING:
            QueryParserProducer._registry.pop("simple", None)
        else:
            QueryParserProducer._registry["simple"] = original_builder
    SimpleQueryParser = parser_module.SimpleQueryParser


def tearDownModule() -> None:
    if _ORIGINAL_CHUNKER is None:
        sys.modules.pop(CHUNKER_NAME, None)
    else:
        sys.modules[CHUNKER_NAME] = _ORIGINAL_CHUNKER
    if _ORIGINAL_PARSER is None:
        sys.modules.pop(PARSER_NAME, None)
    else:
        sys.modules[PARSER_NAME] = _ORIGINAL_PARSER


class _Tokenizer:
    def tokenize(self, text: str) -> list[str]:
        return text.split()


class _Embedder:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.batch_sizes: list[int] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.batch_sizes.append(len(texts))
        if self.error is not None:
            raise self.error
        return [[float(len(text))] for text in texts]

    def dimension(self) -> int:
        return 1


class _Features:
    def extract(self, text: str):
        return SimpleNamespace(entities=[], keywords=[])


class _FakeLLM:
    def __init__(self, response: object = '{"rewritten":"rewritten query"}') -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        self.calls.append(
            {
                "messages": [(message.role, message.content) for message in messages],
                "options": options,
            }
        )
        if isinstance(self.response, Exception):
            raise self.response
        if not isinstance(self.response, str):
            raise TypeError("fake response must be str or Exception")
        return self.response


def _long_query() -> str:
    return "\n".join(
        f"paragraph-{index:03d} " + ("记忆内容" * 24) + "。" for index in range(1000)
    )


def _rendered_warnings(warning) -> list[str]:
    return [call.args[0] % call.args[1:] for call in warning.call_args_list if call.args]


def _parser(
    *,
    rewrite_enabled: bool = False,
    llm: _FakeLLM | None = None,
    embedder: _Embedder | None = None,
):
    llm = llm or _FakeLLM()
    embedder = embedder or _Embedder()
    return (
        SimpleQueryParser(
            _Tokenizer(),
            embedder,
            llm,
            _Features(),
            sanitize=True,
            rewrite_enabled=rewrite_enabled,
        ),
        llm,
        embedder,
    )


class QueryChunkParserTests(unittest.TestCase):
    def test_open_rewrite_calls_once_and_sends_gateway_deadline(self) -> None:
        parser, llm, _ = _parser(rewrite_enabled=True)

        batch = parser.parse_chunks(RetrievalQuery(text="raw query"))

        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(
            llm.calls[0]["options"],
            {
                "temperature": 0,
                "timeout": 4.0,
                "extra_headers": {"X-Mem2-Request-Timeout-Ms": "4000"},
            },
        )
        self.assertEqual(batch.queries[0].rewritten, "rewritten query")

    def test_rewrite_is_skipped_for_very_long_input(self) -> None:
        parser, llm, _ = _parser(rewrite_enabled=True)

        batch = parser.parse_chunks(RetrievalQuery(text="x" * 13000))

        self.assertEqual(llm.calls, [])
        self.assertTrue(batch.rewrite_skipped)
        self.assertEqual(len(batch.queries), 4)

    def test_long_query_uses_eight_chunk_embedding_batches_and_keeps_32(self) -> None:
        parser, _, embedder = _parser()

        batch = parser.parse_chunks(RetrievalQuery(text=_long_query()))

        self.assertEqual(len(batch.queries), 32)
        self.assertTrue(batch.plan.truncated)
        self.assertEqual(embedder.batch_sizes, [8, 8, 8, 8])
        self.assertTrue(
            all(RecallChannel.VECTOR in parsed.channels for parsed in batch.queries)
        )

    def test_long_query_logs_metadata_without_query_content(self) -> None:
        parser, _, _ = _parser()
        query = "private-prefix-" + ("x" * 4100)

        module = sys.modules[PARSER_NAME]
        with patch.object(module.logger, "warning") as warning, patch.object(
            module, "_emit_diagnostic"
        ) as diagnostic:
            parser.parse_chunks(RetrievalQuery(text=query))

        messages = _rendered_warnings(warning)
        plan_messages = [message for message in messages if "Competition long query plan" in message]
        self.assertEqual(len(plan_messages), 1)
        self.assertIn(f"query_chars={len(query)}", plan_messages[0])
        self.assertIn(
            f"query_sha256={hashlib.sha256(query.encode('utf-8')).hexdigest()}",
            plan_messages[0],
        )
        self.assertNotIn(query, plan_messages[0])
        diagnostic.assert_called_once()
        self.assertEqual(diagnostic.call_args.args, ("query.parser", "long_query_plan"))
        self.assertEqual(diagnostic.call_args.kwargs["query_chars"], len(query))
        self.assertEqual(
            diagnostic.call_args.kwargs["query_sha256"],
            hashlib.sha256(query.encode("utf-8")).hexdigest(),
        )
        self.assertNotIn(query, json.dumps(diagnostic.call_args.kwargs))

    def test_short_query_does_not_emit_long_query_plan(self) -> None:
        parser, _, _ = _parser()

        module = sys.modules[PARSER_NAME]
        with patch.object(module.logger, "warning") as warning, patch.object(
            module, "_emit_diagnostic"
        ) as diagnostic:
            parser.parse_chunks(RetrievalQuery(text="short query"))

        messages = _rendered_warnings(warning)
        self.assertFalse(any("Competition long query plan" in message for message in messages))
        diagnostic.assert_not_called()

    def test_embedding_failure_returns_keyword_only_chunks(self) -> None:
        embedder = _Embedder(error=TimeoutError("embedding unavailable"))
        parser, _, _ = _parser(embedder=embedder)

        query = "raw query"

        module = sys.modules[PARSER_NAME]
        with patch.object(module.logger, "warning") as warning, patch.object(
            module, "_emit_diagnostic"
        ) as diagnostic:
            batch = parser.parse_chunks(RetrievalQuery(text=query))

        self.assertEqual(len(batch.queries), 1)
        self.assertTrue(batch.embedding_fallback)
        self.assertNotIn(RecallChannel.VECTOR, batch.queries[0].channels)
        self.assertIn(RecallChannel.KEYWORD, batch.queries[0].channels)
        messages = _rendered_warnings(warning)
        failure_messages = [
            message for message in messages if "Query embedding fallback" in message
        ]
        self.assertEqual(len(failure_messages), 1)
        self.assertIn(
            f"query_sha256={hashlib.sha256(query.encode('utf-8')).hexdigest()}",
            failure_messages[0],
        )
        self.assertIn("batch_chars=9", failure_messages[0])
        diagnostic.assert_called_once()
        self.assertEqual(diagnostic.call_args.args, ("query.embedding", "fallback"))
        self.assertEqual(diagnostic.call_args.kwargs["reason"], "upstream_error")
        self.assertEqual(diagnostic.call_args.kwargs["batch_chars"], len(query))
        self.assertNotIn(query, json.dumps(diagnostic.call_args.kwargs))

    def test_filters_and_as_of_are_inherited_by_every_chunk(self) -> None:
        parser, _, _ = _parser()
        as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)

        batch = parser.parse_chunks(
            RetrievalQuery(
                text="first paragraph\n\nsecond paragraph",
                as_of=as_of,
                extensions={"trace": "value"},
            )
        )

        for parsed in batch.queries:
            self.assertEqual(parsed.as_of, as_of)
            self.assertEqual(parsed.extensions, {"trace": "value"})

    def test_commercial_rewrite_disabled_does_not_call_llm(self) -> None:
        parser, llm, _ = _parser(rewrite_enabled=False)

        batch = parser.parse_chunks(RetrievalQuery(text="raw query"))

        self.assertEqual(llm.calls, [])
        self.assertEqual(batch.queries[0].rewritten, "raw query")

    def test_parse_returns_first_chunk_instead_of_raising(self) -> None:
        parser, _, _ = _parser()

        parsed = parser.parse(RetrievalQuery(text="x" * 13000))

        self.assertTrue(parsed.rewritten)

    def test_rewrite_failure_still_returns_raw_query(self) -> None:
        parser, _, _ = _parser(
            rewrite_enabled=True,
            llm=_FakeLLM(response=TimeoutError("deadline exceeded")),
        )

        batch = parser.parse_chunks(RetrievalQuery(text="raw query"))

        self.assertEqual(batch.queries[0].rewritten, "raw query")


if __name__ == "__main__":
    unittest.main()
