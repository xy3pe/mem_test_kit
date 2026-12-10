"""Canonical daily worker with local caches, config-group overrides, and durable progress."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.dataset_types import MemorySeed
from mem_eval.engine.launcher.manifest import history_build_path, history_from_mapping
from mem_eval.metrics import evaluation_report
from mem_eval.model_access.common_call import (
    ModelCallContext,
    append_audit,
    audit_path,
    current_model_call_context,
    model_call_boundary,
)
from mem_eval.model_access.llm_call import LLMCall
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.observer import snapshot_value
from mem_eval_workbench.daily.daily_query import (
    configured_cutoffs,
    load_memory_config,
    query_job,
    read_json,
    runtime_scope,
    validate_job,
)
from mem_eval_workbench.daily.response_transport import (
    MAX_OUTPUT,
    NO_THINKING,
    LocalTransport,
    current_telemetry_scope,
    telemetry_scope,
)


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
        is_history_job = len(sys.argv) > 1 and sys.argv[1] == "history_build"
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
        uncapped = _env_bool("MINI8_SDK_UNCAPPED", False) and history_job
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
) -> tuple[MemorySeed, ...]:
    """Convert canonical history events into ``MemorySeed`` items under ``MINI8_INFER_ENABLED``."""
    history = history_from_mapping(history_payload["history"])
    effective_infer = _infer_enabled() if infer is None else (bool(infer) and _infer_enabled())
    seeds: list[MemorySeed] = []
    for event in history.events:
        metadata: dict[str, Any] = {
            "event_id": event.event_id,
            "session_id": event.session_id,
            "source_id": str(history_payload["source_id"]),
            "history_id": history.history_id,
            "infer": effective_infer,
        }
        if event.role:
            metadata["role"] = str(event.role)
        if event.timestamp:
            metadata["timestamp"] = event.timestamp
        if event.metadata:
            metadata.update(event.metadata)
        seeds.append(
            MemorySeed(
                key=event.event_id,
                content=event.content,
                source_session_id=event.session_id,
                scope=scope,
                metadata={str(k): str(v) for k, v in metadata.items()},
            )
        )
    return tuple(seeds)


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
        return harness.ingest(seeds, *args, **kwargs)
    finally:
        harness.sut.add = add


def history_job(
    args: argparse.Namespace,
    *,
    harness_factory: Callable[..., Any] = EvalHarness,
) -> int:
    """Execute one canonical ``history_build`` job with telemetry and audited ingest."""
    history_payload = read_json(args.history_artifact)
    history = history_from_mapping(history_payload["history"])
    source_id = str(history_payload["source_id"])
    job = validate_job(args.job_file, "history_build")
    if job.get("history_id") != history.history_id:
        raise ValueError("history job does not match history artifact")

    scope = runtime_scope(history_payload)
    config, memory_payload = load_memory_config(args.memory_config)
    harness = harness_factory(config=config, artifact_dir=args.output_dir)
    infer_default = bool((memory_payload.get("globals") or {}).get("add_infer", True))
    seeds = seeds_from_history(history_payload, scope, infer=infer_default)
    call_context = ModelCallContext.from_environment(
        metadata={"history_id": history.history_id, "source_id": source_id},
    )
    with (
        telemetry_scope(phase="history_build", source_id=source_id, history_id=history.history_id),
        model_call_boundary(call_context),
    ):
        recorded_ingest(harness, seeds, scope=scope)
        persisted = harness.persisted_units(scope)
    key2ids = getattr(harness, "_key2ids", {})  # pylint: disable=protected-access
    key_sessions = getattr(harness, "_key_sessions", {})  # pylint: disable=protected-access
    units_by_id = {
        str(getattr(unit, "id", "")): snapshot_value(unit)
        for unit in persisted
        if getattr(unit, "id", "")
    }
    atomic_write_json(
        Path(args.artifact_root) / history_build_path(history.history_id),
        {
            "schema_version": 2,
            "history_id": history.history_id,
            "source_id": source_id,
            "key2ids": key2ids,
            "key_sessions": key_sessions,
            "units_by_id": units_by_id,
        },
    )
    return 0


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Canonical daily evaluation job worker")
    parser.add_argument("job_kind", choices=("history_build", "query_eval"))
    parser.add_argument("--job-file", required=True)
    parser.add_argument("--history-artifact", required=True)
    parser.add_argument("--query-artifact", default="")
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--memory-config", required=True)
    parser.add_argument("--run-id", default="")
    parser.add_argument("--method-fingerprint", default="")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for canonical history_build and query_eval worker jobs."""
    from mem_eval.model_access import embedding_adapter, llm_adapter
    from mem_eval.model_access.sut_integration import install_evaluation_targets

    cutoffs = configured_cutoffs()
    evaluation_report.CANONICAL_CUTOFFS = cutoffs
    install_evaluation_targets()
    llm_adapter.LLMCall = DailyLLMCall
    embedding_adapter.HttpxTransport = LocalTransport

    args = _parse_args(argv)
    if os.getenv("MINI8_ACCESS_MODE") == "mcp":
        from mem_eval.sut.mcp_client import McpAdapter

        with McpAdapter(os.environ, current_telemetry_scope) as adapter:
            factory = partial(EvalHarness, sut=adapter)
            if args.job_kind == "history_build":
                return history_job(args, harness_factory=factory)
            return query_job(args, harness_factory=factory)

    if args.job_kind == "history_build":
        return history_job(args)
    return query_job(args)


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "DailyLLMCall",
    "history_job",
    "main",
    "recorded_ingest",
    "seeds_from_history",
]
