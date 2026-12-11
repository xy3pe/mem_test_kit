"""LoCoMo adapter parsing and deterministic stub-judge smoke test."""

from __future__ import annotations

from pathlib import Path

import pytest

from mem_eval.benchmark.adapters.locomo import LoCoMoDataset
from mem_eval.engine.workers.ir_runner import Runner
from mem_eval.metrics.ir_metrics import ir_metrics
from mem_eval.metrics.qa_metrics import qa_accuracy

pytestmark = pytest.mark.e2e

_MINI = Path(__file__).with_name("locomo_mini.json")


@pytest.fixture(name="dataset", scope="module")
def _dataset_fixture() -> LoCoMoDataset:
    return LoCoMoDataset(str(_MINI))


def test_seeds_cover_all_turns(dataset: LoCoMoDataset) -> None:
    seeds = {seed.key: seed for seed in dataset.seeds()}
    assert len(seeds) == 8
    assert (
        seeds["sample_0/D1:1"].content
        == "[Alice]: I adopted a golden retriever puppy named Max last weekend."
    )
    assert seeds["sample_0/D1:1"].scope.user == "sample_0"
    assert seeds["sample_1/D1:1"].scope.user == "sample_1"


def test_queries_map_evidence_and_skip_adversarial(dataset: LoCoMoDataset) -> None:
    queries = {query.query_id: query for query in dataset.queries()}
    assert "sample_0_qa2" not in queries
    assert queries["sample_0_qa0"].relevant_keys == {"sample_0/D1:1"}
    assert queries["sample_1_qa0"].relevant_keys == {"sample_1/D1:1", "sample_1/D1:3"}
    assert queries["sample_0_qa1"].metadata["category"] == "4"


def test_end_to_end_with_stub_judge(dataset: LoCoMoDataset) -> None:
    pytest.importorskip("jiuwen_memory")

    def stub_judge(query: str, expected: str, contexts, meta=None) -> float:
        _ = (query, meta)
        needle = expected.split()[0].lower() if expected else ""
        return 1.0 if any(needle in ctx.lower() for ctx in contexts) else 0.0

    runner = Runner([ir_metrics(ks=(5,)), qa_accuracy(judge=stub_judge)])
    result = runner.run(dataset)

    qa = next(metric for metric in result.metrics if metric.name == "qa_accuracy")
    assert qa.detail["qa_cases"] == 3.0
    assert 0.0 <= qa.value <= 1.0
    assert any(key.startswith("acc:") for key in qa.detail)
