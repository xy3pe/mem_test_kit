from __future__ import annotations

import importlib.util
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.type_def import (
    RecallBatch,
    RecallResult,
    RetrievalPipeline,
    ScoredMemoryUnit,
    ScoredUnit,
)
from jiuwen_memory.common.type_def.memory import MemoryUnit, Segment
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.retrieval.discloser_impl.truncating_discloser import TruncatingDiscloser
from jiuwen_memory.retrieval.query_parser import QueryParserProducer
from jiuwen_memory.retrieval.retriever import RetrieverProducer
from jiuwen_memory.retrieval.types import ParsedQuery, RecallChannel, RetrievalQuery

ROOT = Path(__file__).resolve().parents[3]
CHUNKER_PATH = ROOT / "infra/competition_query_chunk_fusion/query_chunker.py"
PARSER_PATH = ROOT / "infra/competition_query_chunk_fusion/simple_query_parser.py"
RETRIEVER_PATH = ROOT / "infra/competition_query_chunk_fusion/pipeline_retriever.py"
CHUNKER_NAME = "jiuwen_memory.retrieval.query_parser_impl.query_chunker"
PARSER_NAME = "jiuwen_memory.retrieval.query_parser_impl.simple_query_parser"
RETRIEVER_NAME = "jiuwen_memory.retrieval.retriever_impl.pipeline_retriever"

_ORIGINALS: dict[str, object | None] = {}
_MISSING = object()
ChunkPlan = None
ParsedQueryBatch = None
PipelineRetriever = None
SimpleQueryParser = None


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def setUpModule() -> None:
    global ChunkPlan, ParsedQueryBatch, PipelineRetriever, SimpleQueryParser
    for name in (CHUNKER_NAME, PARSER_NAME, RETRIEVER_NAME):
        _ORIGINALS[name] = sys.modules.get(name)

    chunker = _load_module(CHUNKER_NAME, CHUNKER_PATH)
    original_query_parser_builder = QueryParserProducer._registry.get("simple", _MISSING)
    parser = _load_module(PARSER_NAME, PARSER_PATH)
    if original_query_parser_builder is _MISSING:
        QueryParserProducer._registry.pop("simple", None)
    else:
        QueryParserProducer._registry["simple"] = original_query_parser_builder

    original_retriever_builder = RetrieverProducer._registry.get("pipeline", _MISSING)
    retriever = _load_module(RETRIEVER_NAME, RETRIEVER_PATH)
    if original_retriever_builder is _MISSING:
        RetrieverProducer._registry.pop("pipeline", None)
    else:
        RetrieverProducer._registry["pipeline"] = original_retriever_builder

    ChunkPlan = chunker.ChunkPlan
    ParsedQueryBatch = parser.ParsedQueryBatch
    PipelineRetriever = retriever.PipelineRetriever
    SimpleQueryParser = parser.SimpleQueryParser


def tearDownModule() -> None:
    for name, original in _ORIGINALS.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


class _Parser:
    def __init__(self, chunks: list[str], original_chunk_count: int | None = None) -> None:
        self._chunks = chunks
        self._original_chunk_count = original_chunk_count or len(chunks)

    def parse_chunks(self, query: RetrievalQuery) -> object:
        parsed = [
            ParsedQuery(
                raw=query.text,
                rewritten=chunk,
                tokens=[chunk],
                keywords=[chunk],
                channels=[RecallChannel.KEYWORD],
            )
            for chunk in self._chunks
        ]
        return ParsedQueryBatch(
            queries=parsed,
            plan=ChunkPlan(
                chunks=tuple(self._chunks),
                original_chunk_count=self._original_chunk_count,
                source_chars=len(query.text),
            ),
        )

    def parse(self, query: RetrievalQuery) -> ParsedQuery:
        raise AssertionError("retriever must use parse_chunks")


class _Tokenizer:
    def tokenize(self, text: str) -> list[str]:
        return text.split()


class _FailingEmbedder:
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise TimeoutError("embedding unavailable")

    def dimension(self) -> int:
        return 1


class _Features:
    def extract(self, text: str):
        return SimpleNamespace(entities=[], keywords=[])


class _Fuser:
    def fuse(self, query: ParsedQuery, batches: list[list[ScoredMemoryUnit]]):
        seen: set[str] = set()
        fused = []
        for batch in batches:
            for candidate in batch:
                if candidate.unit_id in seen:
                    continue
                seen.add(candidate.unit_id)
                fused.append(replace(candidate, score=1.0))
        return fused


class _Domain:
    def __init__(self, *, recall_error: Exception | None = None) -> None:
        self.recall_error = recall_error
        self.recall_calls = 0
        self.get_calls = 0
        self.unit = MemoryUnit(id="mem-shared", segments=[Segment(content="shared memory")])

    def preferred_retrieval_pipeline(self) -> RetrievalPipeline:
        return RetrievalPipeline.RECALL_GET_RANK

    def recall(self, scope, query, *, channels, recall_limit):
        self.recall_calls += 1
        if self.recall_error is not None:
            raise self.recall_error
        candidate = ScoredUnit(
            unit_id=self.unit.id,
            score=0.5,
            channel=RecallChannel.KEYWORD,
        )
        return RecallResult(
            batches=[
                RecallBatch(
                    channel=RecallChannel.KEYWORD,
                    source="fake",
                    candidates=[candidate],
                )
            ]
        )

    def get(self, scope, unit_ids):
        self.get_calls += 1
        return [self.unit]


class _Reranker:
    def __init__(self, *, scores_by_query=None, error: Exception | None = None) -> None:
        self.scores_by_query = scores_by_query or {}
        self.error = error
        self.queries: list[str] = []

    def rerank(self, query: str, texts: list[str]) -> list[float]:
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        score = self.scores_by_query.get(query, 1.0)
        return [score for _ in texts]


def _retriever(parser: _Parser, reranker: _Reranker, domain: _Domain | None = None):
    return PipelineRetriever(
        parser,
        _Fuser(),
        TruncatingDiscloser(),
        None,
        reranker,
        domain_store=domain or _Domain(),
    )


class QueryChunkRetrieverTests(unittest.TestCase):
    scope = Scope(org="competition", user="user-1")

    def test_multi_chunk_rerank_uses_chunk_mean_and_point_reads_once(self) -> None:
        domain = _Domain()
        reranker = _Reranker(scores_by_query={"chunk-1": 1.0, "chunk-2": 3.0})
        result = _retriever(_Parser(["chunk-1", "chunk-2"]), reranker, domain).retrieve(
            self.scope,
            RetrievalQuery(text="raw", top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(domain.recall_calls, 2)
        self.assertEqual(domain.get_calls, 1)
        self.assertEqual(reranker.queries, ["chunk-1", "chunk-2"])
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0].score, 2.0)
        threshold = next(step for step in result.trajectory if step.stage == "threshold")
        self.assertEqual(threshold.detail["calibrated"], "False")

    def test_32_chunks_are_processed_and_original_40_is_reported_as_truncated(self) -> None:
        chunks = [f"chunk-{index}" for index in range(32)]
        domain = _Domain()
        reranker = _Reranker()
        result = _retriever(
            _Parser(chunks, original_chunk_count=40),
            reranker,
            domain,
        ).retrieve(
            self.scope,
            RetrievalQuery(text="raw", top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(domain.recall_calls, 32)
        self.assertEqual(len(reranker.queries), 32)
        self.assertEqual(len(result.items), 1)
        parse = next(step for step in result.trajectory if step.stage == "parse")
        self.assertEqual(parse.detail["truncated"], "True")
        self.assertEqual(parse.detail["dropped_chunks"], "8")

    def test_rerank_backend_error_returns_fused_result(self) -> None:
        reranker = _Reranker(error=BackendError("rerank unavailable"))
        result = _retriever(_Parser(["chunk-1", "chunk-2"]), reranker).retrieve(
            self.scope,
            RetrievalQuery(text="raw", top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(len(result.items), 1)
        rerank = next(step for step in result.trajectory if step.stage == "rerank")
        self.assertEqual(rerank.detail["degraded"], "BackendError")

    def test_all_chunk_recall_errors_return_empty_result_instead_of_raising(self) -> None:
        domain = _Domain(recall_error=BackendError("storage unavailable"))
        result = _retriever(_Parser(["chunk-1", "chunk-2"]), _Reranker(), domain).retrieve(
            self.scope,
            RetrievalQuery(text="raw", top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(result.items, [])
        self.assertEqual(domain.get_calls, 0)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("count=2", result.errors[0].message)

    def test_single_chunk_keeps_calibrated_threshold_path(self) -> None:
        reranker = _Reranker(scores_by_query={"raw": 2.0})
        result = _retriever(_Parser(["chunk-1"]), reranker).retrieve(
            self.scope,
            RetrievalQuery(text="raw", top_k=1, rerank=True, with_trajectory=True),
        )

        threshold = next(step for step in result.trajectory if step.stage == "threshold")
        self.assertEqual(reranker.queries, ["raw"])
        self.assertEqual(threshold.detail["calibrated"], "True")

    def test_single_chunk_uses_rewrite_instead_of_long_raw_for_rerank(self) -> None:
        reranker = _Reranker(scores_by_query={"compressed query": 2.0})
        result = _retriever(_Parser(["compressed query"]), reranker).retrieve(
            self.scope,
            RetrievalQuery(text="x" * 5000, top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(reranker.queries, ["compressed query"])
        self.assertEqual(len(result.items), 1)

    def test_100k_query_returns_when_embedding_and_rerank_fail(self) -> None:
        query = "\n".join(
            f"paragraph-{index:03d} " + ("记忆内容" * 24) + "。"
            for index in range(1000)
        )
        parser = SimpleQueryParser(
            _Tokenizer(),
            _FailingEmbedder(),
            None,
            _Features(),
            sanitize=True,
            rewrite_enabled=False,
        )
        reranker = _Reranker(error=BackendError("rerank unavailable"))
        result = _retriever(parser, reranker, _Domain()).retrieve(
            self.scope,
            RetrievalQuery(text=query, top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(len(result.items), 1)
        parse = next(step for step in result.trajectory if step.stage == "parse")
        self.assertEqual(parse.detail["embedding_fallback"], "True")
        self.assertEqual(parse.detail["truncated"], "True")
        rerank = next(step for step in result.trajectory if step.stage == "rerank")
        self.assertEqual(rerank.detail["degraded"], "BackendError")


if __name__ == "__main__":
    unittest.main()
