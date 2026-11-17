"""评测指标：组件级 IR、性能和端到端 QA。"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS = {
    "QueryEvaluation": ("evaluation_report", "QueryEvaluation"),
    "build_evaluation_report": ("evaluation_report", "build_evaluation_report"),
    "LLMJudge": ("llm_judge", "LLMJudge"),
    "ir_metrics": ("ir_metrics", "ir_metrics"),
    "perf_metrics": ("perf_metrics", "perf_metrics"),
    "qa_accuracy": ("qa_metrics", "qa_accuracy"),
    "render_evaluation_markdown": (
        "evaluation_report",
        "render_evaluation_markdown",
    ),
    "write_evaluation_report": (
        "evaluation_report",
        "write_evaluation_report",
    ),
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
