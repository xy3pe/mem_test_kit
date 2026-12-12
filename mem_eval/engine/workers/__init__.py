"""Evaluation engine workers, runners, and CLI operation backends."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mem_eval.engine.workers import (
        canonical_eval,
        canonical_history,
        canonical_io,
        canonical_query,
        canonical_retry,
        canonical_worker,
        e2e_runner,
        evalctl_commands,
        evalctl_ops,
        ir_runner,
        scheduler_worker,
    )
    from mem_eval.engine.workers.canonical_eval import run_canonical_eval
    from mem_eval.engine.workers.canonical_retry import (
        HistoryRetryRequest,
        QueryRetryRequest,
        retry_failed_history,
        retry_failed_query,
    )
    from mem_eval.engine.workers.canonical_worker import execute_job
    from mem_eval.engine.workers.ir_runner import Metric, Runner, to_json, to_markdown
    from mem_eval.engine.workers.scheduler_worker import SampleExecutor

_EXPORTS = {
    "HistoryRetryRequest": "canonical_retry",
    "Metric": "ir_runner",
    "QueryRetryRequest": "canonical_retry",
    "Runner": "ir_runner",
    "SampleExecutor": "scheduler_worker",
    "canonical_eval": "",
    "canonical_history": "",
    "canonical_io": "",
    "canonical_query": "",
    "canonical_retry": "",
    "canonical_worker": "",
    "e2e_runner": "",
    "evalctl_commands": "",
    "evalctl_ops": "",
    "execute_job": "canonical_worker",
    "ir_runner": "",
    "retry_failed_history": "canonical_retry",
    "retry_failed_query": "canonical_retry",
    "run_canonical_eval": "canonical_eval",
    "scheduler_worker": "",
    "to_json": "ir_runner",
    "to_markdown": "ir_runner",
}

__all__ = [
    "HistoryRetryRequest",
    "Metric",
    "QueryRetryRequest",
    "Runner",
    "SampleExecutor",
    "canonical_eval",
    "canonical_history",
    "canonical_io",
    "canonical_query",
    "canonical_retry",
    "canonical_worker",
    "e2e_runner",
    "evalctl_commands",
    "evalctl_ops",
    "execute_job",
    "ir_runner",
    "retry_failed_history",
    "retry_failed_query",
    "run_canonical_eval",
    "scheduler_worker",
    "to_json",
    "to_markdown",
]


def __getattr__(name: str) -> Any:
    """Load only the public module or object requested by this worker."""
    if name not in _EXPORTS:
        raise AttributeError(name)
    module = _EXPORTS[name]
    loaded = import_module(f".{module or name}", __name__)
    value = getattr(loaded, name) if module else loaded
    globals()[name] = value
    return value
