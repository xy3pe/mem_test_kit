"""Component-level IR evaluation runner, report formatters, and CLI entrypoint.

Deterministic, LLM-free, and offline-importable: ``jiuwen_memory`` is loaded
lazily only when building or summarizing a real SUT configuration.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mem_eval.benchmark.sources.jsonl_dataset import JsonlDataset
from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.dataset_types import (
    CaseOutcome,
    Dataset,
    MetricResult,
    RunResult,
)
from mem_eval.metrics.ir_metrics import ir_metrics
from mem_eval.metrics.perf_metrics import perf_metrics
from mem_eval.sut.eval_harness import EvalHarness

Metric = Callable[[list[CaseOutcome]], list[MetricResult]]

_BACKEND_KEYS: dict[str, str] = {
    "fuser_backend": "fuser",
    "discloser_backend": "discloser",
}
_GLOBAL_KEYS: tuple[str, ...] = (
    "rerank_enabled",
    "vector_enabled",
    "graph_enabled",
    "layers_index_enabled",
    "embedder_dim",
    "chunk_size",
)

logger = logging.getLogger(__name__)


def _default_dataset_path() -> str:
    repo_root = Path(__file__).resolve().parents[3]
    for candidate in (
        repo_root / "tests" / "e2e" / "smoke" / "golden_ir.jsonl",
        repo_root / "datasets" / "golden_ir.jsonl",
    ):
        if candidate.is_file():
            return str(candidate)
    return "golden_ir.jsonl"


def _summarize(config: Any | None) -> dict[str, str]:
    """Summarize effective backend targets and global toggles for report archiving."""
    try:
        from jiuwen_memory.config.config import Config
        from jiuwen_memory.config.defaults import default_context
    except ImportError:
        return {}
    cfg = config or Config()
    ctx = default_context()
    if not cfg.is_empty():
        ctx = ctx.merged(cfg.context())
    summary: dict[str, str] = {}
    for report_key, top in _BACKEND_KEYS.items():
        instance = ctx.namespaces.get(top, {}).get("default")
        summary[report_key] = instance.target if instance is not None else ""
    for key in _GLOBAL_KEYS:
        summary[key] = str(ctx.globals.get(key, ""))
    return summary


def _build_ir_config(fuser: str | None, discloser: str | None) -> Any:
    """Build a JiuwenMemory ``Config`` with optional fuser/discloser overrides."""
    from jiuwen_memory.config.config import Config

    overrides: dict[str, Any] = {}
    if fuser:
        overrides["fuser"] = {"default": fuser}
    if discloser:
        overrides["discloser"] = {"default": discloser}
    return Config.from_dict(overrides)


class Runner:
    """Orchestrate one evaluation run: assemble harness, collect outcomes, aggregate metrics."""

    def __init__(self, metrics: Sequence[Metric]) -> None:
        self._metrics = list(metrics)

    def run(
        self,
        dataset: Dataset,
        config: Any | None = None,
        concurrency: int = 1,
        artifact_dir: str | Path | None = None,
    ) -> RunResult:
        """Execute ``dataset`` via ``EvalHarness`` and evaluate every registered metric."""
        harness = EvalHarness(config=config, artifact_dir=artifact_dir)
        outcomes = harness.evaluate(dataset, concurrency=concurrency)
        results: list[MetricResult] = []
        for metric in self._metrics:
            results.extend(metric(outcomes))
        return RunResult(
            dataset=getattr(dataset, "name", "dataset"),
            n_queries=len(outcomes),
            metrics=results,
            per_case=outcomes,
            config_summary=_summarize(config),
        )


def to_json(run: RunResult) -> dict[str, Any]:
    """Render a ``RunResult`` into a machine-readable JSON dictionary."""
    metrics_payload = {
        metric.name: {"value": metric.value, "detail": metric.detail} for metric in run.metrics
    }
    cases_payload = [
        {
            "query_id": case.query_id,
            "ranked": case.ranked_unit_ids,
            "relevant": sorted(case.relevant_unit_ids),
            "relevant_key_units": case.relevant_key_unit_ids,
            "n_returned": len(case.ranked_unit_ids),
            "context_session_ids": case.context_session_ids,
            "memory_retrieval_e2e_wall_ms": case.memory_retrieval_e2e_wall_ms,
            "storage_recall_wall_ms": case.storage_recall_wall_ms,
        }
        for case in run.per_case
    ]
    return {
        "dataset": run.dataset,
        "n_queries": run.n_queries,
        "config": run.config_summary,
        "metrics": metrics_payload,
        "cases": cases_payload,
    }


def to_markdown(run: RunResult) -> str:
    """Render a ``RunResult`` into a human-readable Markdown summary table."""
    config_items = [f"`{key}={val}`" for key, val in run.config_summary.items()]
    lines = [
        f"# Eval Report — {run.dataset}",
        "",
        f"- queries: **{run.n_queries}**",
        "- config: " + ", ".join(config_items),
        "",
        "| metric | value | detail |",
        "| --- | --- | --- |",
    ]
    for metric in run.metrics:
        detail_parts = [f"{key}={val:g}" for key, val in metric.detail.items()]
        detail = ", ".join(detail_parts) or "-"
        lines.append(f"| {metric.name} | {metric.value:.4f} | {detail} |")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for component-level IR evaluation."""
    parser = argparse.ArgumentParser(description="Component-level IR evaluation")
    parser.add_argument(
        "--dataset",
        default=_default_dataset_path(),
        help="JSONL evaluation benchmark path",
    )
    parser.add_argument(
        "--fuser",
        default=None,
        help="override fuser_backend (rrf | weighted_rrf)",
    )
    parser.add_argument(
        "--discloser",
        default=None,
        help="override discloser_backend (truncating | structured)",
    )
    parser.add_argument(
        "--json",
        default=None,
        help="write machine-readable JSON report to this path",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run component-level IR evaluation from CLI arguments."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    config = _build_ir_config(args.fuser, args.discloser)
    dataset = JsonlDataset(args.dataset)
    runner = Runner([ir_metrics(), perf_metrics()])
    result = runner.run(dataset, config=config)

    logger.info("%s", to_markdown(result))
    if args.json:
        atomic_write_json(args.json, to_json(result))
        logger.info("\n[json] %s", args.json)
    return 0


__all__ = [
    "Metric",
    "Runner",
    "build_parser",
    "main",
    "to_json",
    "to_markdown",
]


if __name__ == "__main__":
    sys.exit(main())
