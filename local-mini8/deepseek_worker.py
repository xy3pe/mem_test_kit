"""Canonical daily worker with local caches, config-group overrides, and durable progress."""

from __future__ import annotations

import os
import sys
from dataclasses import replace
from time import perf_counter

from daily_query import configured_cutoffs, query_job
from evaluation.core.harness import EvalHarness
from evaluation.metrics import evaluation_report
from evaluation.model_access import embedding_adapter, llm_adapter
from evaluation.model_access.common_call import (
    append_audit,
    audit_path,
    current_model_call_context,
)
from evaluation.model_access.llm_call import LLMCall
from evaluation.scripts import canonical_job_worker
from evaluation.sut.harness import SUTAdapter
from response_transport import MAX_OUTPUT, NO_THINKING, LocalTransport, telemetry_scope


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
    def execute(self, request, context):
        history_job = len(sys.argv) > 1 and sys.argv[1] == "history_build"
        if history_job and not _infer_enabled() and _expected_classifier() == "keyword":
            log_path = audit_path()
            if log_path is not None:
                append_audit(
                    {"blocked_stage": str(request.stage)},
                    log_path.with_name("history-llm-guard.jsonl"),
                )
            raise RuntimeError(
                f"Unexpected history LLM call ({request.stage}) when infer=false and classifier=keyword"
            )
        extra = dict(request.extra)
        if not _thinking_enabled():
            extra["extra_body"] = NO_THINKING
            extra.pop("thinking", None)
            reasoning_effort = None
        else:
            reasoning_effort = request.reasoning_effort
        effective = replace(
            request,
            max_tokens=request.max_tokens if _env_bool("MINI8_SDK_UNCAPPED", False) and history_job else _effective_max_tokens(),
            reasoning_effort=reasoning_effort,
            extra=extra,
        )
        self._transport = LocalTransport(response_check=self._response_check)
        return super().execute(effective, context)


_native_ingest = EvalHarness.ingest
_native_seeds = canonical_job_worker._seeds_from_history
_native_sut_add = SUTAdapter.add


def configured_seeds(history_payload, scope, *, infer: bool | None = None):
    effective_infer = (
        _infer_enabled() if infer is None else (bool(infer) and _infer_enabled())
    )
    return _native_seeds(history_payload, scope, infer=effective_infer)


def recorded_ingest(harness, seeds, *args, **kwargs):
    # A killed writer may have updated only one backend. Never replay that event
    # into this same allocation. Native job failure isolates dependent queries.
    path = audit_path().with_name("history-events.jsonl")
    if path.exists() and path.stat().st_size:
        raise RuntimeError(
            "Interrupted history allocation: rebuild this history in a fresh run namespace."
        )
    add = harness.sut.add
    infer_flag = _infer_enabled()
    classifier_expected = _expected_classifier()

    def recorded_add(*args, **kwargs):
        event = current_model_call_context().seed_key
        append_audit({"event": event, "state": "started"}, path)
        start = perf_counter()
        try:
            units = add(*args, **kwargs)
        except Exception as exc:
            append_audit(
                {"event": event, "state": "failed", "error_class": type(exc).__name__},
                path,
            )
            raise
        append_audit(
            {
                "event": event,
                "state": "written",
                "units": [str(u.id) for u in units],
                "wall_ms": (perf_counter() - start) * 1000.0,
            },
            path,
        )
        if not infer_flag:
            if os.getenv("MINI8_ACCESS_MODE") == "mcp":
                classifier_name = harness.sut.classifier
            else:
                classifier_name = type(getattr(getattr(harness.sut.api, "_engine", None), "_classifier", None)).__name__
            if (
                classifier_expected == "keyword"
                and classifier_name != "KeywordClassifier"
            ):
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

    harness.sut.add = recorded_add
    try:
        return _native_ingest(harness, seeds, *args, **kwargs)
    finally:
        harness.sut.add = add


def _history_job_with_telemetry(args):
    history_payload = canonical_job_worker._read_json(args.history_artifact)
    history_id = str(history_payload["history"]["history_id"])
    source_id = str(history_payload["source_id"])
    with telemetry_scope(
        phase="history_build",
        source_id=source_id,
        history_id=history_id,
    ):
        return canonical_job_worker._native_history_job(args)


if __name__ == "__main__":
    cutoffs = configured_cutoffs()
    evaluation_report.CANONICAL_CUTOFFS = cutoffs
    canonical_job_worker.CANONICAL_CUTOFFS = cutoffs
    llm_adapter.LLMCall = DailyLLMCall
    embedding_adapter.HttpxTransport = LocalTransport
    canonical_job_worker._seeds_from_history = configured_seeds
    EvalHarness.ingest = recorded_ingest
    canonical_job_worker._native_history_job = canonical_job_worker._history_job
    canonical_job_worker._history_job = _history_job_with_telemetry
    canonical_job_worker._query_job = query_job
    if os.getenv("MINI8_ACCESS_MODE") == "mcp":
        from functools import partial
        from evaluation.sut.mcp_client import McpAdapter
        from response_transport import current_telemetry_scope
        with McpAdapter(os.environ, current_telemetry_scope) as adapter:
            harness = partial(EvalHarness, sut=adapter)
            canonical_job_worker.EvalHarness = harness
            canonical_job_worker._query_job = partial(query_job, harness_factory=harness)
            raise SystemExit(canonical_job_worker.main())
    raise SystemExit(canonical_job_worker.main())
