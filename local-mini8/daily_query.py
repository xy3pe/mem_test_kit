"""Pinned canonical query protocol with durable, configurable cutoff outcomes and telemetry."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from evaluation.contracts.specs import canonical_sha256
from evaluation.scripts.canonical_job_worker import (
    CANONICAL_CUTOFFS,
    DEFAULT_TASK_PROTOCOL_RESOLVER,
    Context,
    DisclosureLevel,
    EvalHarness,
    ModelCallContext,
    QueryEvaluation,
    TaskProtocolRunner,
    _build_adapters,
    _load_memory_config,
    _load_query_build_payload,
    _provenance_index,
    _read_json,
    _runtime_scope,
    _validate_job,
    _write_json,
    history_build_path,
    history_from_mapping,
    model_call_boundary,
    query_from_mapping,
    query_result_path,
    ranked_provenance_units,
    snapshot_value,
    method_query_extensions,
)
from evaluation.sut.message_visibility import question_message_filter
from failure_diagnosis import (
    extract_history_build_index,
    normalize_agent_memory_contexts,
)
from response_transport import telemetry_scope


def configured_cutoffs() -> tuple[int, ...]:
    raw = os.getenv("MINI8_CUTOFFS", "").strip()
    if not raw:
        return tuple(CANONICAL_CUTOFFS)
    values = tuple(
        sorted({int(item.strip()) for item in raw.split(",") if item.strip()})
    )
    if not values or any(v <= 0 for v in values):
        raise ValueError(f"Invalid MINI8_CUTOFFS: {raw!r}")
    return values


def query_job(args, *, harness_factory=EvalHarness) -> int:
    cutoffs = configured_cutoffs()
    history_payload = _read_json(args.history_artifact)
    query_payload = _read_json(args.query_artifact)
    build_payload = _load_query_build_payload(
        Path(args.artifact_root),
        str(history_payload["history"]["history_id"]),
    )
    history = history_from_mapping(history_payload["history"])
    scope = _runtime_scope(history_payload)
    query = query_from_mapping(query_payload["query"])
    source_id = str(query_payload["source_id"])
    job = _validate_job(args.job_file, "query_eval")
    if (
        job.get("history_id") != history.history_id
        or job.get("query_id") != query.query_id
    ):
        raise ValueError("query job does not match query artifact")
    key_sessions = {
        str(key): [str(value) for value in values]
        for key, values in build_payload["key_sessions"].items()
    }
    config, memory_payload = _load_memory_config(args.memory_config)
    harness = harness_factory(config=config, artifact_dir=args.output_dir)
    settings = memory_payload.get("globals", {})
    schema_enabled = settings.get("schema_temporal_enabled") is True
    extensions = method_query_extensions(query.question, settings)
    message_filter = question_message_filter(source_id, query.question_time)
    call_context = ModelCallContext.from_environment(
        query_id=query.query_id,
        metadata={"history_id": history.history_id, "source_id": source_id},
    )
    with telemetry_scope(
        phase="retrieval",
        source_id=source_id,
        history_id=history.history_id,
        query_id=query.query_id,
    ):
        with model_call_boundary(call_context):
            outcome = harness.sut.search(
                query.question,
                Context(scope=scope, extensions=extensions),
                filters=message_filter,
                as_of=None,
                top_k=cutoffs[-1],
                disclosure=DisclosureLevel.L2 if schema_enabled else DisclosureLevel.L0,
                query_id=query.query_id,
                sample_id=scope.user,
            )
    items = outcome.result.items
    inverse = _provenance_index(build_payload)
    events_by_item = [
        tuple(sorted({event for uid in ids for event in inverse.get(uid, ())}))
        for ids in ranked_provenance_units(outcome.result)
    ]
    sessions_by_item = [
        tuple(
            sorted(
                {session for event in events for session in key_sessions.get(event, ())}
            )
        )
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
    protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
        protocol_query,
        source_id=source_id,
    )
    answer_adapter, judge_adapter = _build_adapters(
        memory_payload,
        timeout_seconds=float(os.getenv("CANONICAL_LLM_TIMEOUT_SECONDS", "120")),
    )
    runner = TaskProtocolRunner(
        protocol=protocol,
        binding=binding,
        answer_adapter=answer_adapter,
        judge_adapter=judge_adapter,
    )
    rows = {}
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
            saved = _read_json(checkpoint)
            if (
                saved.get("fingerprint") == fingerprint
                and saved["row"]["evaluation"]["status"] == "succeeded"
            ):
                rows[str(top_k)] = saved["row"]
                continue
        identity = dict(
            query_id=query.query_id,
            source_id=source_id,
            history_id=history.history_id,
            canonical_family=query.canonical_family,
            raw_family=query.raw_family,
            context_profile_id=str(query_payload["context_profile_id"]),
            feature_arm=os.getenv("CANONICAL_FEATURE_ARM", "baseline"),
            top_k=top_k,
        )
        try:
            with telemetry_scope(
                phase="query_eval",
                source_id=source_id,
                history_id=history.history_id,
                query_id=query.query_id,
                top_k=top_k,
            ):
                execution = runner.execute(
                    protocol_query,
                    [item.content for item in items[:top_k]],
                    context_session_ids=sessions_by_item[:top_k],
                    observe_answer_input=lambda _answer_input: None,
                )
        except Exception as exc:
            failed = QueryEvaluation(
                **identity,
                protocol_id=protocol.protocol_id,
                status="failed",
                retrieval_status="succeeded",
                qa_status="failed",
                relevant_event_ids=query.evidence_event_ids,
                gold_session_ids=query.answer_session_ids,
            )
            row = {
                "evaluation": snapshot_value(failed),
                "error_class": type(exc).__name__,
                "error": str(exc)[:500],
            }
            rows[str(top_k)] = row
            _write_json(checkpoint, {"fingerprint": fingerprint, "row": row})
            continue
        ranked_events = tuple(
            dict.fromkeys(
                event for item_events in events_by_item[:top_k] for event in item_events
            )
        )
        evaluation = QueryEvaluation(
            **identity,
            protocol_id=execution.protocol_id,
            status="succeeded",
            retrieval_status="succeeded",
            qa_status="succeeded",
            ranked_event_ids=ranked_events,
            relevant_event_ids=query.evidence_event_ids,
            events_by_item=tuple(events_by_item[:top_k]),
            sessions_by_item=tuple(sessions_by_item[:top_k]),
            gold_session_ids=query.answer_session_ids,
            judge_score=execution.judge.score,
            judge_passed=execution.judge.passed,
            primary_metric_name=execution.judge.primary_metric_name,
            primary_metric_value=execution.judge.primary_metric_value,
            cache_status=execution.cache_status,
            prompt_tokens=execution.prompt_tokens,
            completion_tokens=execution.completion_tokens,
            upstream_requests=execution.upstream_requests,
            latency_ms=(
                outcome.public_wall_ms
                + execution.answer_latency_ms
                + execution.judge_latency_ms
            ),
            metrics={
                "memory_retrieval_e2e_wall_ms": outcome.public_wall_ms,
                **({"storage_recall_wall_ms": outcome.storage_recall_wall_ms}
                   if outcome.storage_recall_wall_ms is not None else {}),
                "answer_latency_ms": execution.answer_latency_ms,
                "judge_latency_ms": execution.judge_latency_ms,
                "retrieved_context_count": float(len(items[:top_k])),
                **{
                    f"judge_{key}": float(value)
                    for key, value in execution.judge.metadata.items()
                    if isinstance(value, (int, float)) and not isinstance(value, bool)
                },
            },
        )
        rows[str(top_k)] = {
            "protocol_binding": snapshot_value(execution.binding),
            "answer": snapshot_value(execution.answer),
            "answer_raw": execution.answer_raw,
            "judge": snapshot_value(execution.judge),
            "judge_outputs": execution.judge_outputs,
            "evaluation": snapshot_value(evaluation),
        }
        _write_json(checkpoint, {"fingerprint": fingerprint, "row": rows[str(top_k)]})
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
    _write_json(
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
    _write_json(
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
