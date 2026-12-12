"""Execute canonical query cutoffs (retrieval, snapshot persistence, QA protocol, scoring)."""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.benchmark import QueryCase
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.contracts.sut import SearchRequest
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher.manifest import query_result_path, retrieval_snapshot_path
from mem_eval.engine.workers.canonical_io import (
    collect_query_usage,
    is_strict_number,
    record_sut_query_audit,
    sut_usage_metrics,
    usage_from_sut_observations,
    write_json,
)
from mem_eval.metrics.context_tokens import count_context_tokens
from mem_eval.metrics.report_models import QueryEvaluation
from mem_eval.model_access.common_call import ModelCallContext, model_call_boundary
from mem_eval.model_access.task_protocol_runner import TaskProtocolRunner
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.harness import SUTSearchOptions
from mem_eval.sut.message_visibility import question_message_filter
from mem_eval.sut.observer import snapshot_value
from mem_eval.sut.schema_temporal import ranked_provenance_units


@dataclass(frozen=True)
class QueryEvaluationSpec:
    """Inputs for assembling a validated per-(query, top_k) ``QueryEvaluation``."""

    query: QueryCase
    query_payload: Mapping[str, Any]
    history: Any
    top_k: int
    retrieval_status: str
    qa_status: str
    protocol_id: str
    provenance_status: str = "supported"
    ranked_events: tuple[str, ...] = ()
    events_by_item: tuple[tuple[str, ...], ...] = ()
    sessions_by_item: tuple[tuple[str, ...], ...] = ()
    execution: Any | None = None
    usage: Mapping[str, Any] | None = None
    metrics: Mapping[str, float] | None = None


@dataclass(frozen=True)
class QueryRuntime:
    """Resolved execution context for running all cutoffs of one canonical query job."""

    args: argparse.Namespace
    query: QueryCase
    query_payload: Mapping[str, Any]
    history: Any
    scope: Any
    build_payload: Mapping[str, Any]
    key_sessions: Mapping[str, list[str]]
    inverse: Mapping[str, tuple[str, ...]]
    extensions: Mapping[str, Any]
    schema_enabled: bool
    call_context: ModelCallContext
    protocol_query: QueryCase
    binding: Any
    runner: TaskProtocolRunner
    cutoffs: tuple[int, ...]
    harness: EvalHarness | None
    http_client: Any | None


@dataclass(frozen=True)
class _CutoffRetrieval:
    items: list[Any]
    provenance_status: str
    events_by_item: list[tuple[str, ...]]
    sessions_by_item: list[tuple[str, ...]]
    public_wall_ms: float
    storage_wall_ms: float | None
    native_result: Any
    query_observations: tuple[Any, ...]
    sut_usage: dict[str, Any]
    http_observation_cursor: int


def write_query_state(
    args: argparse.Namespace,
    *,
    query: QueryCase,
    history: Any,
    extensions: Mapping[str, Any],
    rows: Mapping[str, Any],
) -> None:
    """Persist intermediate or final query evaluation state to artifact and worker dirs."""
    payload = {
        "schema_version": 4,
        "query_id": query.query_id,
        "history_id": history.history_id,
        "extensions": snapshot_value(extensions),
        "cutoffs": snapshot_value(rows),
    }
    write_json(Path(args.artifact_root) / query_result_path(query.query_id), payload)
    write_json(Path(args.output_dir) / "query_execution.json", payload)


def _save_state(runtime: QueryRuntime, rows: Mapping[str, Any]) -> None:
    write_query_state(
        runtime.args,
        query=runtime.query,
        history=runtime.history,
        extensions=runtime.extensions,
        rows=rows,
    )


def build_query_evaluation(
    spec: QueryEvaluationSpec | None = None, **overrides: Any
) -> QueryEvaluation:
    """Construct a ``QueryEvaluation`` record from a ``QueryEvaluationSpec`` or kwargs."""
    if spec is not None and overrides:
        raise ValueError("pass either spec or keyword overrides, not both")
    cfg = spec if spec is not None else QueryEvaluationSpec(**overrides)
    usage = cfg.usage or {}
    ret_ok = cfg.retrieval_status == "succeeded"
    exe = cfg.execution
    cache_status = "unknown" if exe is None else exe.cache_status
    if cache_status == "hit" and usage.get("upstream_requests", 0):
        cache_status = "miss" if usage.get("cache", {}).get("miss", 0) else "bypass"
    return QueryEvaluation(
        query_id=cfg.query.query_id,
        source_id=str(cfg.query_payload["source_id"]),
        history_id=cfg.history.history_id,
        canonical_family=cfg.query.canonical_family,
        raw_family=cfg.query.raw_family,
        protocol_id=cfg.protocol_id,
        context_profile_id=str(cfg.query_payload["context_profile_id"]),
        feature_arm=os.getenv("CANONICAL_FEATURE_ARM", "baseline"),
        top_k=cfg.top_k,
        status="succeeded" if (ret_ok and cfg.qa_status == "succeeded") else "failed",
        retrieval_status=cfg.retrieval_status,
        qa_status=cfg.qa_status,
        provenance_status=cfg.provenance_status,
        usage_observed=bool(usage.get("usage_observed", False)),
        ranked_event_ids=cfg.ranked_events,
        relevant_event_ids=cfg.query.evidence_event_ids,
        events_by_item=cfg.events_by_item if ret_ok else None,
        sessions_by_item=cfg.sessions_by_item if ret_ok else None,
        gold_session_ids=cfg.query.answer_session_ids,
        judge_score=None if exe is None else exe.judge.score,
        judge_passed=None if exe is None else exe.judge.passed,
        primary_metric_name="" if exe is None else exe.judge.primary_metric_name,
        primary_metric_value=None if exe is None else exe.judge.primary_metric_value,
        cache_status=cache_status,
        prompt_tokens=int(usage.get("prompt_tokens", 0)),
        completion_tokens=int(usage.get("completion_tokens", 0)),
        upstream_requests=int(usage.get("upstream_requests", 0)),
        latency_ms=None,
        metrics=dict(cfg.metrics or {}),
    )


def _runtime_eval(runtime: QueryRuntime, top_k: int, **fields: Any) -> QueryEvaluation:
    return build_query_evaluation(
        query=runtime.query,
        query_payload=runtime.query_payload,
        history=runtime.history,
        top_k=top_k,
        **fields,
    )


def _execute_http_search(
    runtime: QueryRuntime, top_k: int, audit_path: Path, cursor: int
) -> _CutoffRetrieval:
    store_id = runtime.build_payload["sut_scope"]["store_id"]
    exec_id = canonical_sha256(
        {"schema_version": 1, "query_id": runtime.query.query_id, "top_n": top_k}
    )
    if runtime.http_client is None:
        raise ValueError("missing HTTP SUT client")
    res = runtime.http_client.search(
        SearchRequest(
            store_id=store_id,
            query_id=runtime.query.query_id,
            retrieval_execution_id=exec_id,
            question=runtime.query.question,
            top_n=top_k,
        )
    )
    items = list(res.items)
    prov_values = [item.provenance_status.value for item in items]
    prov_status = (
        "supported"
        if not prov_values or all(v == "supported" for v in prov_values)
        else ("partial" if any(v == "supported" for v in prov_values) else "unavailable")
    )
    sessions_by_item = [
        tuple(item.source_session_ids)
        or tuple(
            sorted({s for ev in item.source_event_ids for s in runtime.key_sessions.get(ev, ())})
        )
        for item in items
    ]
    obs = runtime.http_client.read_observations(
        store_id, watermark=res.observation_watermark, after_sequence=cursor
    )
    next_cursor = max(cursor, max(item.sequence for item in obs)) if obs else cursor
    query_obs = tuple(item for item in obs if item.query_id == runtime.query.query_id)
    record_sut_query_audit(
        query_obs, audit_path, query_id=runtime.query.query_id, run_id=runtime.args.run_id
    )
    return _CutoffRetrieval(
        items=items,
        provenance_status=prov_status,
        events_by_item=[tuple(item.source_event_ids) for item in items],
        sessions_by_item=sessions_by_item,
        public_wall_ms=res.retrieval_wall_ms,
        storage_wall_ms=res.raw_response.get("storage_recall_wall_ms"),
        native_result=res,
        query_observations=query_obs,
        sut_usage=usage_from_sut_observations(query_obs),
        http_observation_cursor=next_cursor,
    )


def _execute_jiuwen_search(runtime: QueryRuntime, top_k: int, cursor: int) -> _CutoffRetrieval:
    if runtime.harness is None:
        raise RuntimeError("Jiuwen EvalHarness is not initialized")
    from jiuwen_memory.common.type_def import Context
    from jiuwen_memory.retrieval.types import DisclosureLevel

    options = SUTSearchOptions(
        filters=question_message_filter(
            str(runtime.query_payload["source_id"]), runtime.query.question_time
        ),
        as_of=None,
        top_k=top_k,
        disclosure=DisclosureLevel.L2 if runtime.schema_enabled else DisclosureLevel.L0,
        query_id=runtime.query.query_id,
        sample_id=runtime.scope.user,
    )
    with model_call_boundary(runtime.call_context):
        outcome = runtime.harness.sut.search(
            runtime.query.question,
            Context(scope=runtime.scope, extensions=runtime.extensions),
            options,
        )
    events_by_item = [
        tuple(sorted({ev for uid in ids for ev in runtime.inverse.get(uid, ())}))
        for ids in ranked_provenance_units(outcome.result)
    ]
    sessions_by_item = [
        tuple(sorted({sess for ev in evs for sess in runtime.key_sessions.get(ev, ())}))
        for evs in events_by_item
    ]
    return _CutoffRetrieval(
        items=list(outcome.result.items),
        provenance_status="supported",
        events_by_item=events_by_item,
        sessions_by_item=sessions_by_item,
        public_wall_ms=outcome.public_wall_ms,
        storage_wall_ms=outcome.storage_recall_wall_ms,
        native_result=outcome.result,
        query_observations=(),
        sut_usage={},
        http_observation_cursor=cursor,
    )


def _assemble_success_metrics(
    retrieval: _CutoffRetrieval,
    execution: Any,
    usage: Mapping[str, Any],
    context_metrics: Mapping[str, int],
    content_count: int,
) -> dict[str, float]:
    metrics: dict[str, float] = {
        "memory_retrieval_e2e_wall_ms": float(retrieval.public_wall_ms),
        "answer_latency_ms": execution.answer_latency_ms,
        "judge_latency_ms": execution.judge_latency_ms,
        "retrieved_context_count": float(content_count),
        **sut_usage_metrics(retrieval.sut_usage),
        **{k: float(v) for k, v in context_metrics.items()},
    }
    if retrieval.storage_wall_ms is not None:
        metrics["storage_recall_wall_ms"] = float(retrieval.storage_wall_ms)
    for stage in ("answer", "judge"):
        stage_usage = usage.get("by_stage", {}).get(stage, {})
        if stage_usage.get("upstream_latency_count", 0) > 0:
            metrics[f"{stage}_upstream_latency_ms"] = float(stage_usage["upstream_latency_ms_sum"])
    for key, value in execution.judge.metadata.items():
        if is_strict_number(value):
            metrics[f"judge_{key}"] = float(value)
    return metrics


def _write_retrieval_snapshot(
    runtime: QueryRuntime,
    top_k: int,
    retrieval: _CutoffRetrieval,
    context_metrics: Mapping[str, int],
    search_usage: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str], tuple[str, ...]]:
    contents = [str(item.content) for item in retrieval.items[:top_k]]
    ranked_events = tuple(
        dict.fromkeys(ev for row in retrieval.events_by_item[:top_k] for ev in row)
    )
    ranked_ids = [
        str(getattr(item, "unit_id", None) or getattr(item, "native_id", ""))
        for item in retrieval.items
    ]
    common = {
        "status": "succeeded",
        "provenance_status": retrieval.provenance_status,
        "requested_top_n": top_k,
        "returned_count": len(retrieval.items),
        "public_wall_ms": retrieval.public_wall_ms,
        "storage_recall_wall_ms": retrieval.storage_wall_ms,
        "ranked_unit_ids": ranked_ids,
        "ranked_items": snapshot_value(retrieval.items),
        "contents": contents,
        "events_by_item": [list(row) for row in retrieval.events_by_item],
        "context_session_ids": [list(row) for row in retrieval.sessions_by_item],
        "returned_text_tokens": context_metrics["returned_text_tokens"],
        "sut_observations": snapshot_value(retrieval.query_observations),
        "sut_usage": retrieval.sut_usage,
        "cost": search_usage,
    }
    relpath = retrieval_snapshot_path(runtime.query.query_id, top_k)
    snapshot_path = Path(runtime.args.artifact_root) / relpath
    write_json(
        snapshot_path,
        {
            "schema_version": 1,
            "query_id": runtime.query.query_id,
            "history_id": runtime.history.history_id,
            "native_result": snapshot_value(retrieval.native_result),
            "item_count": context_metrics["item_count"],
            **common,
        },
    )
    record = {"artifact_path": relpath, "artifact_sha256": sha256_file(snapshot_path), **common}
    return record, contents, ranked_events


def _audit_http_failure(runtime: QueryRuntime, audit_path: Path) -> None:
    if runtime.http_client is None:
        return
    store_id = runtime.build_payload["sut_scope"]["store_id"]
    try:
        st = runtime.http_client.status(store_id)
        obs = runtime.http_client.read_observations(store_id, watermark=st.observation_watermark)
        record_sut_query_audit(
            obs, audit_path, query_id=runtime.query.query_id, run_id=runtime.args.run_id
        )
    except Exception as obs_err:
        err_payload = {
            "status": "unavailable",
            "error_type": type(obs_err).__name__,
            "query_id": runtime.query.query_id,
        }
        write_json(Path(runtime.args.output_dir) / "sut-observation-error.json", err_payload)


def _record_cutoff_failure(
    runtime: QueryRuntime, top_k: int, rows: dict[str, Any], audit_offset: int, exc: Exception
) -> str:
    audit_path = Path(runtime.args.output_dir) / "api_audit.jsonl"
    _audit_http_failure(runtime, audit_path)
    usage = collect_query_usage(audit_path, runtime.query.query_id, start_offset=audit_offset)
    ret = rows.get(str(top_k), {}).get("retrieval")
    ret_map = ret if isinstance(ret, Mapping) else {}
    ret_ok = ret_map.get("status") == "succeeded"
    events = tuple(tuple(str(v) for v in r) for r in ret_map.get("events_by_item", ()))
    sessions = tuple(tuple(str(v) for v in r) for r in ret_map.get("context_session_ids", ()))
    metrics: dict[str, float] = {"failure": 1.0}
    if ret_map:
        metrics["memory_retrieval_e2e_wall_ms"] = float(ret_map["public_wall_ms"])
        metrics["returned_text_tokens"] = float(ret_map["returned_text_tokens"])
        metrics.update(sut_usage_metrics(ret_map.get("sut_usage", {})))
    evaluation = _runtime_eval(
        runtime,
        top_k,
        retrieval_status="succeeded" if ret_ok else "failed",
        qa_status="failed" if ret_ok else "unavailable",
        protocol_id=runtime.binding.resolved_protocol,
        provenance_status=str(ret_map.get("provenance_status", "unavailable")),
        ranked_events=tuple(dict.fromkeys(ev for row in events for ev in row)),
        events_by_item=events,
        sessions_by_item=sessions,
        usage=usage,
        metrics=metrics,
    )
    fallback = {"status": "failed", "requested_top_n": top_k, "error_type": type(exc).__name__}
    rows[str(top_k)] = {
        **rows.get(str(top_k), {}),
        "status": "failed",
        "error": {"type": type(exc).__name__, "message": str(exc)[:4000]},
        "retrieval": ret or fallback,
        "cost": usage,
        "evaluation": snapshot_value(evaluation),
    }
    _save_state(runtime, rows)
    return f"top{top_k}: {type(exc).__name__}: {exc}"


def _run_cutoff(
    runtime: QueryRuntime, top_k: int, rows: dict[str, Any], cursor: int
) -> tuple[int, str | None]:
    audit_path = Path(runtime.args.output_dir) / "api_audit.jsonl"
    audit_offset = audit_path.stat().st_size if audit_path.is_file() else 0
    try:
        retrieval = (
            _execute_http_search(runtime, top_k, audit_path, cursor)
            if runtime.http_client is not None
            else _execute_jiuwen_search(runtime, top_k, cursor)
        )
        ctx_metrics = count_context_tokens(
            [str(item.content) for item in retrieval.items[:top_k]], ()
        )
        search_usage = collect_query_usage(
            audit_path, runtime.query.query_id, start_offset=audit_offset
        )
        ret_record, contents, ranked_events = _write_retrieval_snapshot(
            runtime, top_k, retrieval, ctx_metrics, search_usage
        )
        shared_eval = {
            "retrieval_status": "succeeded",
            "provenance_status": retrieval.provenance_status,
            "ranked_events": ranked_events,
            "events_by_item": tuple(retrieval.events_by_item[:top_k]),
            "sessions_by_item": tuple(retrieval.sessions_by_item[:top_k]),
        }
        ret_eval = _runtime_eval(
            runtime,
            top_k,
            qa_status="unavailable",
            protocol_id=runtime.binding.resolved_protocol,
            usage=search_usage,
            metrics={
                "memory_retrieval_e2e_wall_ms": float(retrieval.public_wall_ms),
                "retrieved_context_count": float(len(contents)),
                "returned_text_tokens": float(ctx_metrics["returned_text_tokens"]),
            },
            **shared_eval,
        )
        rows[str(top_k)] = {
            "retrieval": ret_record,
            "cost": search_usage,
            "evaluation": snapshot_value(ret_eval),
        }
        _save_state(runtime, rows)

        def observe_answer_input(answer_input: Any) -> None:
            ctx_metrics.update(
                count_context_tokens(answer_input.contexts, answer_input.rendered_context_fragments)
            )

        execution = runtime.runner.execute(
            runtime.protocol_query,
            contents,
            context_session_ids=retrieval.sessions_by_item[:top_k],
            observe_answer_input=observe_answer_input,
        )
        usage = collect_query_usage(audit_path, runtime.query.query_id, start_offset=audit_offset)
        metrics = _assemble_success_metrics(retrieval, execution, usage, ctx_metrics, len(contents))
        evaluation = _runtime_eval(
            runtime,
            top_k,
            qa_status="succeeded",
            protocol_id=execution.protocol_id,
            execution=execution,
            usage=usage,
            metrics=metrics,
            **shared_eval,
        )
        wall_ms = (
            retrieval.public_wall_ms + execution.answer_latency_ms + execution.judge_latency_ms
        )
        has_hit = int(usage.get("cache", {}).get("hit", 0)) > 0 or bool(
            getattr(execution, "has_cache_hit", False)
        )
        upstream_ms = wall_ms if (evaluation.cache_status != "hit" and not has_hit) else None
        evaluation = replace(evaluation, latency_ms=wall_ms, upstream_latency_ms=upstream_ms)
        cost = {
            **usage,
            "answer_latency_ms": execution.answer_latency_ms,
            "judge_latency_ms": execution.judge_latency_ms,
        }
        rows[str(top_k)].update(
            protocol_binding=snapshot_value(execution.binding),
            answer=snapshot_value(execution.answer),
            answer_raw=execution.answer_raw,
            judge=snapshot_value(execution.judge),
            judge_outputs=list(execution.judge_outputs),
            cost=cost,
            evaluation=snapshot_value(evaluation),
        )
        _save_state(runtime, rows)
        return retrieval.http_observation_cursor, None
    except Exception as exc:
        return cursor, _record_cutoff_failure(runtime, top_k, rows, audit_offset, exc)


def execute_query_cutoffs(runtime: QueryRuntime) -> int:
    """Run all configured cutoffs for a prepared ``QueryRuntime`` and close HTTP client."""
    rows: dict[str, Any] = {}
    errors: list[str] = []
    cursor = 0
    try:
        for top_k in runtime.cutoffs:
            cursor, error = _run_cutoff(runtime, top_k, rows, cursor)
            if error is not None:
                errors.append(error)
    finally:
        if runtime.http_client is not None:
            runtime.http_client.close()
    if errors:
        raise RuntimeError("; ".join(errors))
    return 0
