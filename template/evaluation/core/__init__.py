"""评估框架核心抽象：数据集、采集、编排、报告。"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS = {
    "EvalHarness": ("harness", "EvalHarness"),
    "Runner": ("runner", "Runner"),
    "Metric": ("runner", "Metric"),
    "Dataset": ("types", "Dataset"),
    "MemorySeed": ("types", "MemorySeed"),
    "QueryCase": ("types", "QueryCase"),
    "CaseOutcome": ("types", "CaseOutcome"),
    "MetricResult": ("types", "MetricResult"),
    "RunResult": ("types", "RunResult"),
    "to_json": ("report", "to_json"),
    "to_markdown": ("report", "to_markdown"),
}

__all__ = tuple(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
    value = getattr(import_module(f".{module_name}", __name__), attribute)
    globals()[name] = value
    return value
