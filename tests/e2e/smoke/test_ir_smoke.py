"""IR evaluation smoke test on the deterministic golden fixture."""

from __future__ import annotations

from pathlib import Path

import pytest

from mem_eval.benchmark.sources.jsonl_dataset import JsonlDataset
from mem_eval.engine.workers.ir_runner import Runner
from mem_eval.metrics.ir_metrics import ir_metrics
from mem_eval.metrics.perf_metrics import perf_metrics

pytestmark = pytest.mark.e2e

_GOLDEN = Path(__file__).with_name("golden_ir.jsonl")


@pytest.fixture(name="run_result", scope="module")
def _run_result_fixture():
    pytest.importorskip("jiuwen_memory")
    dataset = JsonlDataset(str(_GOLDEN))
    runner = Runner([ir_metrics(ks=(1, 3, 5)), perf_metrics()])
    return runner.run(dataset)


def _metric(result, name: str) -> float:
    return next(metric.value for metric in result.metrics if metric.name == name)


def test_dataset_loaded(run_result) -> None:
    assert run_result.n_queries == 4


def test_recall_covers_relevant(run_result) -> None:
    assert _metric(run_result, "recall@5") >= 0.75


def test_ranking_is_meaningful(run_result) -> None:
    assert _metric(run_result, "mrr") > 0.3
    assert _metric(run_result, "ndcg@5") > 0.3


def test_perf_metrics_present(run_result) -> None:
    assert _metric(run_result, "trajectory_stage_sum_ms.p50") >= 0.0
    assert _metric(run_result, "retrieved_tokens.avg") > 0.0
