from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from typing import Any

from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.retrieval.types import RetrievalQuery
from jiuwen_memory.retrieval.query_parser import QueryParserProducer

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "infra/competition_query_rewrite/simple_query_parser.py"
MODULE_NAME = "jiuwen_memory.retrieval.query_parser_impl.simple_query_parser"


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
        return [1.0]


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
            raise TypeError("test response must be str or Exception")
        return self.response


SimpleQueryParser = None
REWRITE_SYSTEM_PROMPT = None
_ORIGINAL_MODULE = None
_MISSING = object()


def setUpModule() -> None:
    global SimpleQueryParser, REWRITE_SYSTEM_PROMPT, _ORIGINAL_MODULE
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
    REWRITE_SYSTEM_PROMPT = module._REWRITE_SYSTEM_PROMPT


def tearDownModule() -> None:
    if _ORIGINAL_MODULE is None:
        sys.modules.pop(MODULE_NAME, None)
    else:
        sys.modules[MODULE_NAME] = _ORIGINAL_MODULE


def _parse(
    text: str,
    response: object = '{"rewritten":"rewritten query"}',
    *,
    enabled: bool = True,
):
    llm = _FakeLLM(response)
    tokenizer = _Tokenizer()
    embedder = _Embedder()
    parser = SimpleQueryParser(
        tokenizer,
        embedder,
        llm,
        rewrite_enabled=enabled,
    )
    parsed = parser.parse(RetrievalQuery(text=text))
    return parsed, llm, tokenizer, embedder


class QueryRewriteOverlayTests(unittest.TestCase):
    def test_uses_latest_prompt_and_single_query_data_block(self) -> None:
        parsed, llm, _, _ = _parse("  Who likes fish & <owners>?  ")

        self.assertEqual(parsed.rewritten, "rewritten query")
        self.assertEqual(len(llm.calls), 1)
        messages = llm.calls[0]["messages"]
        self.assertEqual(messages[0], ("system", REWRITE_SYSTEM_PROMPT))
        self.assertEqual(
            messages[1],
            ("user", "<current_query>\n  Who likes fish &amp; &lt;owners>?  \n</current_query>"),
        )
        self.assertEqual(llm.calls[0]["options"], {"temperature": 0, "timeout": 4.0})

    def test_prompt_requires_non_null_json_and_has_no_context_contract(self) -> None:
        self.assertIn('Return {"rewritten": "..."}', REWRITE_SYSTEM_PROMPT)
        self.assertIn("Never return null.", REWRITE_SYSTEM_PROMPT)
        self.assertNotIn("<recent_context>", REWRITE_SYSTEM_PROMPT)

    def test_code_fenced_json_is_accepted(self) -> None:
        parsed, _, _, _ = _parse(
            "raw query",
            '```json\n{"rewritten":"fenced rewrite"}\n```',
        )

        self.assertEqual(parsed.rewritten, "fenced rewrite")

    def test_valid_rewrite_drives_tokenizer_and_embedder(self) -> None:
        parsed, _, tokenizer, embedder = _parse("raw query")

        self.assertEqual(tokenizer.inputs, ["rewritten query"])
        self.assertEqual(embedder.inputs, ["rewritten query"])
        self.assertEqual(parsed.raw, "raw query")

    def test_invalid_contracts_fallback_to_raw_query(self) -> None:
        responses = [
            "not json",
            ["not", "text"],
            '{"rewritten":null}',
            '{"rewritten":""}',
            '{"rewritten":123}',
            '{"other":"value"}',
        ]
        for response in responses:
            with self.subTest(response=response):
                parsed, _, _, embedder = _parse("raw query", response)
                self.assertEqual(parsed.rewritten, "raw query")
                self.assertEqual(embedder.inputs, ["raw query"])

    def test_llm_exception_falls_back_to_raw_query(self) -> None:
        parsed, _, _, _ = _parse("raw query", TimeoutError("rewrite deadline exceeded"))

        self.assertEqual(parsed.rewritten, "raw query")

    def test_output_length_uses_larger_of_raw_length_and_512(self) -> None:
        short_raw, _, _, _ = _parse("raw", json.dumps({"rewritten": "x" * 512}))
        self.assertEqual(short_raw.rewritten, "x" * 512)

        too_long, _, _, _ = _parse("raw", json.dumps({"rewritten": "x" * 513}))
        self.assertEqual(too_long.rewritten, "raw")

        long_raw = "r" * 600
        allowed, _, _, _ = _parse(long_raw, json.dumps({"rewritten": "x" * 600}))
        self.assertEqual(allowed.rewritten, "x" * 600)

    def test_disabled_rewrite_does_not_call_llm(self) -> None:
        parsed, llm, _, _ = _parse("raw query", enabled=False)

        self.assertEqual(parsed.rewritten, "raw query")
        self.assertEqual(llm.calls, [])

    def test_empty_query_does_not_call_llm(self) -> None:
        parsed, llm, _, _ = _parse("   ")

        self.assertEqual(parsed.rewritten, "   ")
        self.assertEqual(llm.calls, [])


if __name__ == "__main__":
    unittest.main()
