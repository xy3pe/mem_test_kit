from __future__ import annotations

import unittest
from types import SimpleNamespace

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.type_def import RetrievalPipeline, ScoredMemoryUnit
from jiuwen_memory.common.type_def.memory import MemoryUnit, Segment
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.retrieval.discloser_impl.truncating_discloser import TruncatingDiscloser
from jiuwen_memory.retrieval.retriever_impl.pipeline_retriever import PipelineRetriever
from jiuwen_memory.retrieval.types import ParsedQuery, RecallChannel, RetrievalQuery


class _Parser:
    def parse(self, query: RetrievalQuery) -> ParsedQuery:
        return ParsedQuery(
            raw=query.text,
            rewritten=query.text,
            tokens=["candidate"],
            channels=[RecallChannel.KEYWORD],
        )


class _Fuser:
    def fuse(self, query: ParsedQuery, batches: object) -> list[object]:
        return []


class _Domain:
    def __init__(self, candidates: list[object]) -> None:
        self._candidates = candidates
        self.calls = 0

    def preferred_retrieval_pipeline(self) -> RetrievalPipeline:
        return RetrievalPipeline.RETRIEVE

    def retrieve(self, scope: Scope, query: ParsedQuery, fuser: object, **kwargs: object):
        self.calls += 1
        return SimpleNamespace(candidates=self._candidates, errors=[])


class _RecordingReranker:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, list[str]]] = []
        self.scores = [0.5]

    def rerank(self, query: str, texts: list[str]) -> list[float]:
        self.calls.append((query, texts))
        if self.error is not None:
            raise self.error
        return self.scores[: len(texts)]


def _candidate() -> object:
    unit = MemoryUnit(
        id="mem-1",
        segments=[Segment(content="candidate content")],
    )
    return ScoredMemoryUnit(unit=unit, score=0.9, channel=RecallChannel.KEYWORD)


def _retriever(reranker: _RecordingReranker) -> PipelineRetriever:
    domain = _Domain([_candidate()])
    return PipelineRetriever(
        _Parser(),
        _Fuser(),
        TruncatingDiscloser(),
        None,
        reranker,
        domain_store=domain,
    )


class RerankFallbackOverlayTests(unittest.TestCase):
    scope = Scope(org="competition", user="user-1")

    def test_exactly_8000_characters_still_enters_rerank(self) -> None:
        reranker = _RecordingReranker()
        result = _retriever(reranker).retrieve(
            self.scope,
            RetrievalQuery(text="x" * 8000, top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(len(reranker.calls), 1)
        self.assertEqual(len(result.items), 1)
        threshold = next(step for step in result.trajectory if step.stage == "threshold")
        self.assertEqual(threshold.detail["calibrated"], "True")

    def test_over_8000_characters_skips_rerank_and_continues(self) -> None:
        reranker = _RecordingReranker()
        result = _retriever(reranker).retrieve(
            self.scope,
            RetrievalQuery(text="x" * 8001, top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(reranker.calls, [])
        self.assertEqual(len(result.items), 1)
        rerank = next(step for step in result.trajectory if step.stage == "rerank")
        self.assertEqual(rerank.detail["skipped"], "query_too_long")
        threshold = next(step for step in result.trajectory if step.stage == "threshold")
        self.assertEqual(threshold.detail["calibrated"], "False")

    def test_backend_error_degrades_and_continues(self) -> None:
        reranker = _RecordingReranker(error=BackendError("simulated rerank failure"))
        result = _retriever(reranker).retrieve(
            self.scope,
            RetrievalQuery(text="short query", top_k=1, rerank=True, with_trajectory=True),
        )

        self.assertEqual(len(reranker.calls), 1)
        self.assertEqual(len(result.items), 1)
        rerank = next(step for step in result.trajectory if step.stage == "rerank")
        self.assertEqual(rerank.detail["degraded"], "BackendError")
        threshold = next(step for step in result.trajectory if step.stage == "threshold")
        self.assertEqual(threshold.detail["calibrated"], "False")


if __name__ == "__main__":
    unittest.main()
