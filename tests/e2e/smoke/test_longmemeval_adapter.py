"""LongMemEval adapter parsing and deterministic stub-judge smoke test."""

from __future__ import annotations

from pathlib import Path

import pytest

from mem_eval.benchmark.adapters.longmemeval import LongMemEvalDataset
from mem_eval.engine.workers.ir_runner import Runner
from mem_eval.metrics.ir_metrics import ir_metrics
from mem_eval.metrics.qa_metrics import qa_accuracy

pytestmark = pytest.mark.e2e

_MINI = Path(__file__).with_name("longmemeval_mini.json")


@pytest.fixture(name="dataset", scope="module")
def _dataset_fixture() -> LongMemEvalDataset:
    return LongMemEvalDataset(str(_MINI))


def test_seeds_per_turn_isolated_by_question(dataset: LongMemEvalDataset) -> None:
    seeds = {seed.key: seed for seed in dataset.seeds()}
    assert len(seeds) == 6
    assert seeds["lme_0/s1#0"].content.startswith("[user]: I just adopted a golden retriever")
    assert seeds["lme_0/s1#0"].scope.user == "lme_0"
    assert seeds["lme_1_abs/s1#0"].scope.user == "lme_1_abs"


def test_queries_evidence_bucket_and_abstention(dataset: LongMemEvalDataset) -> None:
    queries = {query.query_id: query for query in dataset.queries()}
    assert queries["lme_0"].relevant_keys == {"lme_0/s1#0"}
    assert queries["lme_0"].metadata["bucket"] == "single-session-user"
    assert queries["lme_0"].metadata["question_date"] == "2023/05/20 (Sat) 10:30"
    assert queries["lme_1_abs"].metadata["abstention"] == "true"
    assert queries["lme_1_abs"].relevant_keys == set()


def test_end_to_end_with_stub_judge(dataset: LongMemEvalDataset) -> None:
    pytest.importorskip("jiuwen_memory")

    def stub_judge(query: str, expected: str, contexts, meta=None) -> float:
        _ = (query, expected)
        if (meta or {}).get("abstention") == "true":
            return 1.0
        return 1.0 if any("retriever" in ctx.lower() for ctx in contexts) else 0.0

    runner = Runner([ir_metrics(ks=(5,)), qa_accuracy(judge=stub_judge)])
    result = runner.run(dataset)

    qa = next(metric for metric in result.metrics if metric.name == "qa_accuracy")
    assert qa.detail["qa_cases"] == 2.0
    assert any(key.startswith("acc:") for key in qa.detail)
    recall5 = next(metric.value for metric in result.metrics if metric.name == "recall@5")
    assert recall5 > 0.0
