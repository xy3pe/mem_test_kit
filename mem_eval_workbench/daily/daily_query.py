"""Pinned canonical query protocol with durable cutoff checkpoints and telemetry."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.launcher.freeze import CANONICAL_CUTOFFS
from mem_eval.engine.launcher.manifest import (
    history_from_mapping,
    query_from_mapping,
    query_result_path,
)
from mem_eval.engine.lifecycle import (
    allocation_from_mapping,
    apply_allocation_to_environment,
    restore_source_scope,
)
from mem_eval.engine.workers import canonical_io
from mem_eval.metrics.evaluation_report import QueryEvaluation
from mem_eval.metrics.failure_diagnosis import (
    extract_history_build_index,
    normalize_agent_memory_contexts,
)
from mem_eval.model_access.common_call import ModelCallContext, model_call_boundary
from mem_eval.model_access.qa_adapter_factory import build_qa_adapters
from mem_eval.model_access.task_protocol_runner import TaskProtocolRunner
from mem_eval.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.harness import SUTSearchOptions
from mem_eval.sut.message_visibility import question_message_filter
from mem_eval.sut.observer import snapshot_value
from mem_eval.sut.schema_temporal import method_query_extensions, ranked_provenance_units
from mem_eval_workbench.daily.telemetry_scope import telemetry_scope


def configured_cutoffs() -> tuple[int, ...]:
    """Parse configured ``MINI8_CUTOFFS`` or fall back to ``CANONICAL_CUTOFFS``."""
    raw = os.getenv("MINI8_CUTOFFS", "").strip()
    if not raw:
        return tuple(CANONICAL_CUTOFFS)
    values = tuple(sorted({int(item.strip()) for item in raw.split(",") if item.strip()}))
    if not values or any(v <= 0 for v in values):
        raise ValueError(f"Invalid MINI8_CUTOFFS: {raw!r}")
    return values


def read_json(path: str | Path) -> dict[str, Any]:
    """Read a UTF-8 JSON object from disk."""
    return dict(canonical_io.read_json(path))


def validate_job(job_file: str | Path, expected_kind: str) -> dict[str, Any]:
    """Read and validate a canonical job descriptor file (envelope or flat dict)."""
    raw = read_json(job_file)
    if "job" in raw:
        nested = raw["job"]
        if not isinstance(nested, Mapping):
            raise ValueError("job file must contain a job object")
        job: Mapping[str, Any] = nested
    else:
        job = raw
    if job.get("kind") != expected_kind:
        raise ValueError(f"Expected job kind {expected_kind!r}, got {job.get('kind')!r}")
    return dict(job)


def load_memory_config(path: str | Path) -> tuple[Any, dict[str, Any]]:
    """Load memory configuration YAML/JSON and build ``jiuwen_memory.config.Config``."""
    return canonical_io.load_memory_config(path)


def runtime_scope(history_payload: Mapping[str, Any]) -> Any:
    """Build ``jiuwen_memory.common.type_def.Scope`` from a canonical history artifact."""
    return canonical_io.runtime_scope(history_payload)


def load_query_build_payload(artifact_root: Path, history_id: str) -> dict[str, Any]:
    """Load the sealed history query index or full history-build artifact."""
    return dict(canonical_io.load_query_build_payload(artifact_root, history_id))


def provenance_index(build_payload: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """Resolve transitive ``unit_id -> (event_id, ...)`` provenance index."""
    return canonical_io.provenance_index(build_payload)


def _evaluate_cutoff(
    runner: TaskProtocolRunner,
    protocol_query: Any,
    *,
    top_k: int,
    eval_ctx: Mapping[str, Any],
) -> dict[str, Any]:
    items = eval_ctx["items"]
    events_by_item = eval_ctx["events_by_item"]
    sessions_by_item = eval_ctx["sessions_by_item"]
    outcome = eval_ctx["outcome"]
    identity = {
        "query_id": eval_ctx["query"].query_id,
        "source_id": eval_ctx["source_id"],
        "history_id": eval_ctx["history"].history_id,
        "canonical_family": eval_ctx["query"].canonical_family,
        "raw_family": eval_ctx["query"].raw_family,
        "context_profile_id": str(eval_ctx["query_payload"]["context_profile_id"]),
        "feature_arm": os.getenv("CANONICAL_FEATURE_ARM", "baseline"),
        "top_k": top_k,
    }
    try:
        with telemetry_scope(
            phase="query_eval",
            source_id=eval_ctx["source_id"],
            history_id=eval_ctx["history"].history_id,
            query_id=eval_ctx["query"].query_id,
            top_k=top_k,
        ):
            execution = runner.execute(
                protocol_query,
                [item.content for item in items[:top_k]],
                context_session_ids=sessions_by_item[:top_k],
                observe_answer_input=lambda _answer_input: None,
            )
    except Exception as exc:  # noqa: BLE001
        failed = QueryEvaluation(
            **identity,
            protocol_id=eval_ctx["protocol_id"],
            status="failed",
            retrieval_status="succeeded",
            qa_status="failed",
            relevant_event_ids=eval_ctx["query"].evidence_event_ids,
            gold_session_ids=eval_ctx["query"].answer_session_ids,
        )
        return {
            "evaluation": snapshot_value(failed),
            "error_class": type(exc).__name__,
            "error": str(exc)[:500],
        }

    ranked_events = tuple(
        dict.fromkeys(event for item_events in events_by_item[:top_k] for event in item_events)
    )
    metrics_map: dict[str, float] = {
        "memory_retrieval_e2e_wall_ms": outcome.public_wall_ms,
        "answer_latency_ms": execution.answer_latency_ms,
        "judge_latency_ms": execution.judge_latency_ms,
        "retrieved_context_count": float(len(items[:top_k])),
    }
    if outcome.storage_recall_wall_ms is not None:
        metrics_map["storage_recall_wall_ms"] = outcome.storage_recall_wall_ms
    for key, value in execution.judge.metadata.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            metrics_map[f"judge_{key}"] = float(value)

    evaluation = QueryEvaluation(
        **identity,
        protocol_id=execution.protocol_id,
        status="succeeded",
        retrieval_status="succeeded",
        qa_status="succeeded",
        ranked_event_ids=ranked_events,
        relevant_event_ids=eval_ctx["query"].evidence_event_ids,
        events_by_item=tuple(events_by_item[:top_k]),
        sessions_by_item=tuple(sessions_by_item[:top_k]),
        gold_session_ids=eval_ctx["query"].answer_session_ids,
        judge_score=execution.judge.score,
        judge_passed=execution.judge.passed,
        primary_metric_name=execution.judge.primary_metric_name,
        primary_metric_value=execution.judge.primary_metric_value,
        cache_status=execution.cache_status,
        prompt_tokens=execution.prompt_tokens,
        completion_tokens=execution.completion_tokens,
        upstream_requests=execution.upstream_requests,
        latency_ms=(
            outcome.public_wall_ms + execution.answer_latency_ms + execution.judge_latency_ms
        ),
        metrics=metrics_map,
    )
    return {
        "protocol_binding": snapshot_value(execution.binding),
        "answer": snapshot_value(execution.answer),
        "answer_raw": execution.answer_raw,
        "judge": snapshot_value(execution.judge),
        "judge_outputs": execution.judge_outputs,
        "evaluation": snapshot_value(evaluation),
    }


def query_job(args: Any, *, harness_factory: Callable[..., Any] = EvalHarness) -> int:
    """Execute one canonical query_eval job across all configured cutoffs."""
    from jiuwen_memory.common.type_def import Context
    from jiuwen_memory.retrieval.types import DisclosureLevel

    cutoffs = configured_cutoffs()
    history_payload = read_json(args.history_artifact)
    query_payload = read_json(args.query_artifact)
    build_payload = load_query_build_payload(
        Path(args.artifact_root), str(history_payload["history"]["history_id"])
    )
    history = history_from_mapping(history_payload["history"])
    scope = runtime_scope(history_payload)
    query = query_from_mapping(query_payload["query"])
    source_id = str(query_payload["source_id"])
    job = validate_job(args.job_file, "query_eval")
    if job.get("history_id") != history.history_id or job.get("query_id") != query.query_id:
        raise ValueError("query job does not match query artifact")
    if build_payload.get("build_mode") == "readonly_reuse":
        if not isinstance(build_payload.get("reuse"), Mapping):
            raise ValueError("readonly reuse build requires reuse evidence")
        if not isinstance(build_payload.get("allocation"), Mapping):
            raise ValueError("readonly reuse build requires source allocation")
        allocation = allocation_from_mapping(build_payload["allocation"])
        apply_allocation_to_environment(allocation)
        scope = restore_source_scope(scope, allocation.scope)

    key_sessions = {
        str(key): [str(value) for value in values]
        for key, values in build_payload["key_sessions"].items()
    }
    config, memory_payload = load_memory_config(args.memory_config)
    config = canonical_io.with_strong_milvus_config(config, memory_payload)
    harness = harness_factory(config=config, artifact_dir=args.output_dir)
    settings = memory_payload.get("globals", {})
    schema_enabled = settings.get("schema_temporal_enabled") is True
    extensions = method_query_extensions(query.question, settings)
    message_filter = question_message_filter(source_id, query.question_time)
    call_context = ModelCallContext.from_environment(
        query_id=query.query_id,
        metadata={"history_id": history.history_id, "source_id": source_id},
    )
    search_opts = SUTSearchOptions(
        filters=message_filter,
        as_of=None,
        top_k=cutoffs[-1],
        disclosure=DisclosureLevel.L2 if schema_enabled else DisclosureLevel.L0,
        query_id=query.query_id,
        sample_id=scope.user,
    )
    with (
        telemetry_scope(
            phase="retrieval",
            source_id=source_id,
            history_id=history.history_id,
            query_id=query.query_id,
        ),
        model_call_boundary(call_context),
    ):
        outcome = harness.sut.search(
            query.question, Context(scope=scope, extensions=extensions), options=search_opts
        )

    items = outcome.result.items
    inverse = provenance_index(build_payload)
    events_by_item = [
        tuple(sorted({event for uid in ids for event in inverse.get(uid, ())}))
        for ids in ranked_provenance_units(outcome.result)
    ]
    sessions_by_item = [
        tuple(sorted({sess for ev in events for sess in key_sessions.get(ev, ())}))
        for events in events_by_item
    ]
    protocol_query = replace(
        query,
        metadata={
            **query.metadata,
            "source_id": source_id,
            "query_id": query.query_id,
            "question_type": query.raw_family,
        },
    )
    protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(protocol_query, source_id=source_id)
    answer_adapter, judge_adapter = build_qa_adapters(
        memory_payload, timeout_seconds=float(os.getenv("CANONICAL_LLM_TIMEOUT_SECONDS", "120"))
    )
    runner = TaskProtocolRunner(
        protocol=protocol,
        binding=binding,
        answer_adapter=answer_adapter,
        judge_adapter=judge_adapter,
    )

    eval_ctx = {
        "items": items,
        "events_by_item": events_by_item,
        "sessions_by_item": sessions_by_item,
        "outcome": outcome,
        "query": query,
        "history": history,
        "source_id": source_id,
        "query_payload": query_payload,
        "protocol_id": protocol.protocol_id,
    }
    rows: dict[str, Any] = {}
    for top_k in cutoffs:
        checkpoint = Path(args.output_dir) / f"cutoff-{top_k}.json"
        fingerprint = canonical_sha256(
            {
                "run": args.run_id,
                "method": args.method_fingerprint,
                "query": query_payload,
                "cutoff": top_k,
                "ranked": snapshot_value(items[:top_k]),
                "events": events_by_item[:top_k],
                "sessions": sessions_by_item[:top_k],
            }
        )
        if checkpoint.exists():
            saved = read_json(checkpoint)
            if (
                saved.get("fingerprint") == fingerprint
                and saved["row"]["evaluation"]["status"] == "succeeded"
            ):
                rows[str(top_k)] = saved["row"]
                continue
        row = _evaluate_cutoff(runner, protocol_query, top_k=top_k, eval_ctx=eval_ctx)
        rows[str(top_k)] = row
        atomic_write_json(checkpoint, {"fingerprint": fingerprint, "row": row})

    ranked_snapshot = snapshot_value(items)
    units_by_id = (
        build_payload["units_by_id"]
        if isinstance(build_payload.get("units_by_id"), dict)
        else extract_history_build_index(build_payload)["units_by_id"]
    )
    retrieved_contexts = list(
        normalize_agent_memory_contexts(
            ranked_snapshot,
            events_by_item=events_by_item,
            sessions_by_item=sessions_by_item,
            units_by_id=units_by_id,
            top_k=cutoffs[-1],
        )
    )
    atomic_write_json(
        Path(args.artifact_root) / query_result_path(query.query_id),
        {
            "schema_version": 4,
            "query_id": query.query_id,
            "history_id": history.history_id,
            "extensions": snapshot_value(extensions),
            "cutoffs": rows,
            "retrieved_contexts": retrieved_contexts,
        },
    )
    atomic_write_json(
        Path(args.output_dir) / "query_execution.json",
        {
            "schema_version": 4,
            "query_id": query.query_id,
            "history_id": history.history_id,
            "extensions": snapshot_value(extensions),
            "ranked_unit_ids": [item.unit_id for item in items],
            "filters": message_filter,
            "ranked_items": ranked_snapshot,
            "events_by_item": events_by_item,
            "context_session_ids": sessions_by_item,
            "cutoffs": rows,
        },
    )
    return 0


__all__ = [
    "configured_cutoffs",
    "load_memory_config",
    "load_query_build_payload",
    "provenance_index",
    "query_job",
    "read_json",
    "runtime_scope",
    "validate_job",
]
