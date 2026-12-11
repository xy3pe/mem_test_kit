"""Canonical daily worker with local caches, config-group overrides, and durable progress."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from functools import partial
from time import perf_counter
from typing import Any

from mem_eval.common.contracts.dataset_types import MemorySeed
from mem_eval.engine.workers import canonical_history, canonical_io, canonical_worker
from mem_eval.metrics import evaluation_report
from mem_eval.model_access.common_call import (
    append_audit,
    audit_path,
    current_model_call_context,
)
from mem_eval.model_access.llm_call import LLMCall
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval_workbench.daily.daily_query import configured_cutoffs, query_job
from mem_eval_workbench.daily.response_transport import (
    MAX_OUTPUT,
    NO_THINKING,
    LocalTransport,
    current_telemetry_scope,
    telemetry_scope,
)

_NATIVE_INGEST = EvalHarness.ingest
_NATIVE_SEEDS_FROM_HISTORY = canonical_history.seeds_from_history
_NATIVE_RUN_HISTORY_JOB = canonical_worker.run_history_job


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _effective_max_tokens() -> int:
    raw = os.getenv("MINI8_MAX_TOKENS", "").strip()
    return int(raw) if raw else MAX_OUTPUT


def _thinking_enabled() -> bool:
    return _env_bool("MINI8_THINKING_ENABLED", False)


def _infer_enabled() -> bool:
    return _env_bool("MINI8_INFER_ENABLED", True)


def _expected_classifier() -> str:
    return os.getenv("MINI8_CLASSIFIER", "").strip().lower()


class DailyLLMCall(LLMCall):
    """LLMCall subclass enforcing daily thinking/token overrides and infer=false LLM guards."""

    def execute(self, request: Any, context: Any) -> Any:
        """Execute ``request`` via ``LocalTransport`` with daily config-group constraints."""
        is_history_job = (
            len(sys.argv) > 1 and sys.argv[1] == "history_build"
        ) or current_telemetry_scope().get("phase") == "history_build"
        if is_history_job and not _infer_enabled() and _expected_classifier() == "keyword":
            log_path = audit_path()
            if log_path is not None:
                append_audit(
                    {"blocked_stage": str(request.stage)},
                    log_path.with_name("history-llm-guard.jsonl"),
                )
            raise RuntimeError(
                f"Unexpected history LLM call ({request.stage}) "
                "when infer=false and classifier=keyword"
            )
        extra = dict(request.extra)
        if not _thinking_enabled():
            extra["extra_body"] = NO_THINKING
            extra.pop("thinking", None)
            reasoning_effort = None
        else:
            reasoning_effort = request.reasoning_effort
        uncapped = _env_bool("MINI8_SDK_UNCAPPED", False) and is_history_job
        effective = replace(
            request,
            max_tokens=request.max_tokens if uncapped else _effective_max_tokens(),
            reasoning_effort=reasoning_effort,
            extra=extra,
        )
        self._transport = LocalTransport(response_check=self._config.response_check)
        return super().execute(effective, context)


def seeds_from_history(
    history_payload: Mapping[str, Any],
    scope: Any,
    *,
    infer: bool | None = None,
) -> list[MemorySeed]:
    """Build canonical ``MemorySeed`` items while enforcing ``MINI8_INFER_ENABLED``."""
    effective_infer = _infer_enabled() if infer is None else (bool(infer) and _infer_enabled())
    return _NATIVE_SEEDS_FROM_HISTORY(history_payload, scope, infer=effective_infer)


def recorded_ingest(
    harness: EvalHarness,
    seeds: Sequence[MemorySeed],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Wrap ``EvalHarness.ingest`` with per-event journal auditing and classifier verification."""
    active_audit = audit_path()
    if active_audit is None:
        raise RuntimeError("Missing active audit path for recorded_ingest")
    path = active_audit.with_name("history-events.jsonl")
    if path.exists() and path.stat().st_size:
        raise RuntimeError(
            "Interrupted history allocation: rebuild this history in a fresh run namespace."
        )
    add = harness.sut.add
    infer_flag = _infer_enabled()
    classifier_expected = _expected_classifier()

    def _recorded_add(*add_args: Any, **add_kwargs: Any) -> Any:
        event = current_model_call_context().seed_key
        append_audit({"event": event, "state": "started"}, path)
        start = perf_counter()
        try:
            units = add(*add_args, **add_kwargs)
        except Exception as exc:
            append_audit(
                {"event": event, "state": "failed", "error_class": type(exc).__name__}, path
            )
            raise
        append_audit(
            {
                "event": event,
                "state": "written",
                "units": [str(unit.id) for unit in units],
                "wall_ms": (perf_counter() - start) * 1000.0,
            },
            path,
        )
        if not infer_flag:
            if os.getenv("MINI8_ACCESS_MODE") == "mcp":
                classifier_name = harness.sut.classifier
            else:
                engine = getattr(harness.sut.api, "_engine", None)
                classifier_name = type(getattr(engine, "_classifier", None)).__name__
            if classifier_expected == "keyword" and classifier_name != "KeywordClassifier":
                raise RuntimeError(
                    f"Expected KeywordClassifier for infer=false, got {classifier_name}"
                )
            append_audit(
                {
                    "event": event,
                    "infer": False,
                    "classifier": classifier_name,
                    "unit_count": len(units),
                },
                path.with_name("infer-writes.jsonl"),
            )
        return units

    harness.sut.add = _recorded_add
    try:
        return _NATIVE_INGEST(harness, seeds, *args, **kwargs)
    finally:
        harness.sut.add = add


def history_job(args: argparse.Namespace) -> int:
    """Execute one canonical ``history_build`` job with daily telemetry scope."""
    history_payload = canonical_io.read_json(args.history_artifact)
    history_id = str(history_payload["history"]["history_id"])
    source_id = str(history_payload["source_id"])
    with telemetry_scope(phase="history_build", source_id=source_id, history_id=history_id):
        return _NATIVE_RUN_HISTORY_JOB(args)


def build_parser() -> argparse.ArgumentParser:
    """Return the canonical worker CLI parser accepting all launcher flags."""
    return canonical_worker.build_parser()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return canonical_worker.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for canonical history_build and query_eval worker jobs."""
    args = _parse_args(argv)
    from mem_eval.model_access import embedding_adapter, llm_adapter
    from mem_eval.model_access.sut_integration import install_evaluation_targets

    cutoffs = configured_cutoffs()
    prev_report_cutoffs = evaluation_report.CANONICAL_CUTOFFS
    prev_io_cutoffs = canonical_io.CANONICAL_CUTOFFS
    prev_llm_call = llm_adapter.LLMCall
    prev_embed_transport = embedding_adapter.HttpxTransport
    prev_history_seeds = canonical_history.seeds_from_history
    prev_worker_seeds = canonical_worker.seeds_from_history
    prev_worker_priv_seeds = canonical_worker._seeds_from_history  # pylint: disable=protected-access
    prev_ingest = EvalHarness.ingest
    prev_history_job = canonical_worker.run_history_job
    prev_query_job = canonical_worker.run_query_job
    prev_history_harness = canonical_history.EvalHarness
    prev_worker_harness = canonical_worker.EvalHarness

    try:
        evaluation_report.CANONICAL_CUTOFFS = cutoffs
        canonical_io.CANONICAL_CUTOFFS = cutoffs
        install_evaluation_targets()
        llm_adapter.LLMCall = DailyLLMCall
        embedding_adapter.HttpxTransport = LocalTransport
        canonical_history.seeds_from_history = seeds_from_history
        canonical_worker.seeds_from_history = seeds_from_history
        canonical_worker._seeds_from_history = seeds_from_history  # pylint: disable=protected-access
        EvalHarness.ingest = recorded_ingest
        canonical_worker.run_history_job = history_job
        canonical_worker.run_query_job = query_job

        if os.getenv("MINI8_ACCESS_MODE") == "mcp":
            from mem_eval.sut.mcp_client import McpAdapter

            with McpAdapter(os.environ, current_telemetry_scope) as adapter:
                factory = partial(EvalHarness, sut=adapter)
                canonical_history.EvalHarness = factory  # type: ignore[assignment]
                canonical_worker.EvalHarness = factory  # type: ignore[assignment]
                canonical_worker.run_query_job = partial(query_job, harness_factory=factory)
                return canonical_worker.execute_job(args)

        return canonical_worker.execute_job(args)
    finally:
        evaluation_report.CANONICAL_CUTOFFS = prev_report_cutoffs
        canonical_io.CANONICAL_CUTOFFS = prev_io_cutoffs
        llm_adapter.LLMCall = prev_llm_call
        embedding_adapter.HttpxTransport = prev_embed_transport
        canonical_history.seeds_from_history = prev_history_seeds
        canonical_worker.seeds_from_history = prev_worker_seeds
        canonical_worker._seeds_from_history = prev_worker_priv_seeds  # pylint: disable=protected-access
        EvalHarness.ingest = prev_ingest
        canonical_worker.run_history_job = prev_history_job
        canonical_worker.run_query_job = prev_query_job
        canonical_history.EvalHarness = prev_history_harness
        canonical_worker.EvalHarness = prev_worker_harness


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "DailyLLMCall",
    "build_parser",
    "history_job",
    "main",
    "recorded_ingest",
    "seeds_from_history",
]
