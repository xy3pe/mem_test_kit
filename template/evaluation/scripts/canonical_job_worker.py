#!/usr/bin/env python3
"""Execute one canonical history-build or query-evaluation subprocess job."""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Any, Mapping

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from jiuwen_memory.common.type_def import Context, Scope
from jiuwen_memory.retrieval.types import DisclosureLevel
from jiuwen_memory.config.config import Config
from jiuwen_memory_entry.core.config_loader import load_layer

from evaluation.contracts.benchmark import QueryCase
from evaluation.control.canonical_launcher import (
    history_build_path,
    history_from_mapping,
    query_from_mapping,
    query_result_path,
)
from evaluation.control.memory_store_lifecycle import (
    MemoryStoreLifecycle,
    allocation_from_environment,
    apply_allocation_to_environment,
)
from evaluation.control.memory_store_reuse import persisted_unit_content
from evaluation.core.harness import EvalHarness
from evaluation.core.types import MemorySeed
from evaluation.metrics.add_usage import collect_add_usage, sum_add_usage
from evaluation.metrics.evaluation_report import CANONICAL_CUTOFFS, QueryEvaluation
from evaluation.model_access.common_call import (
    ContentPolicyRejected, ModelCallContext, model_call_boundary,
)
from evaluation.model_access.llm_adapter import LLMAdapter
from evaluation.model_access.qa_adapter_factory import build_qa_adapters
from evaluation.model_access.task_protocol_runner import TaskProtocolRunner
from evaluation.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from evaluation.sut.backend_clients import open_memory_store_backends
from evaluation.sut.observer import snapshot_value
from evaluation.sut.schema_temporal import ranked_provenance_units, temporal_extensions


def _read_json(path: str | Path) -> Mapping[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"expected JSON object: {path}")
    return payload


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(snapshot_value(payload), handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _load_memory_config(path: str | Path) -> tuple[Config, Mapping[str, Any]]:
    raw = load_layer(str(path))
    payload = raw.get("memory_api", raw) if isinstance(raw, Mapping) else raw
    if not isinstance(payload, Mapping):
        raise ValueError("memory config root must be a mapping")
    return Config.from_dict(payload), payload


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _runtime_scope(payload: Mapping[str, Any]) -> Scope:
    raw = payload.get("runtime_scope")
    if not isinstance(raw, Mapping):
        raise ValueError("history artifact runtime_scope must be an object")
    return Scope(
        org=str(raw["org"]),
        user=str(raw["user"]),
        agent=str(raw.get("agent", "")),
        session=str(raw.get("session", "")),
    )


def _validate_job(path: str | Path, kind: str) -> Mapping[str, Any]:
    payload = _read_json(path)
    job = payload.get("job")
    if not isinstance(job, Mapping):
        raise ValueError("job file must contain a job object")
    if job.get("kind") != kind:
        raise ValueError(f"job kind differs: expected {kind}, got {job.get('kind')}")
    return job


def _seeds_from_history(
    history_payload: Mapping[str, Any],
    scope: Scope,
) -> list[MemorySeed]:
    history = history_from_mapping(history_payload["history"])
    answer_sessions = tuple(
        sorted(
            {
                session_id
                for query_payload in history_payload.get("queries", ())
                for session_id in query_payload.get("answer_session_ids", ())
            }
        )
    )
    seeds: list[MemorySeed] = []
    for event in history.events:
        metadata = {
            str(key): str(value)
            for key, value in event.metadata.items()
        }
        metadata.update(
            {
                "session_id": event.session_id,
                "turn_id": event.turn_id,
                "role": event.role,
                "infer": True,
            }
        )
        seeds.append(
            MemorySeed(
                key=event.event_id,
                content=event.content,
                scope=scope,
                tags=[event.session_id],
                metadata=metadata,
                occurred_at=_parse_datetime(event.timestamp),
                source_session_id=event.session_id,
                answer_session_ids=answer_sessions,
                question_type=str(
                    history.metadata.get("question_type", "")
                ),
            )
        )
    return seeds


def _history_job(args: argparse.Namespace) -> int:
    class_payload = _read_json(args.history_artifact)
    history = history_from_mapping(class_payload["history"])
    job = _validate_job(args.job_file, "history_build")
    if job.get("history_id") != history.history_id:
        raise ValueError("history job does not match history artifact")
    scope = _runtime_scope(class_payload)
    seeds = _seeds_from_history(class_payload, scope)
    sample_id = int(class_payload["sample_id"])
    artifact_store_root = Path(args.artifact_root).resolve()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    config, _memory_payload = _load_memory_config(args.memory_config)
    run_store_path = Path(args.run_store).resolve()
    from evaluation.storage.artifact_store import ArtifactStore
    from evaluation.storage.run_store import RunStore

    run_store = RunStore(run_store_path)
    artifacts = ArtifactStore(artifact_store_root)
    lifecycle = MemoryStoreLifecycle(run_store, artifacts)
    allocation = allocation_from_environment(
        run_id=args.run_id,
        sample_id=sample_id,
        sample_attempt=int(args.attempt),
        scope=scope,
        method_fingerprint=args.method_fingerprint,
        purpose="canonical_history_build",
    )
    lifecycle.ensure_allocation(allocation)
    apply_allocation_to_environment(allocation)

    harness = EvalHarness(config=config, artifact_dir=output_dir)
    started = perf_counter()
    add_wall_ms = harness.ingest(seeds)
    history_wall_ms = (perf_counter() - started) * 1000
    usage = collect_add_usage(output_dir / "api_audit.jsonl", set(add_wall_ms))
    turns = [
        {
            "event_id": seed.key,
            "session_id": seed.source_session_id,
            "turn_id": seed.metadata["turn_id"],
            "wall_ms": add_wall_ms[seed.key],
            "usage": usage.get(seed.key, {}),
        }
        for seed in seeds
    ]
    _write_json(output_dir / "add_metrics.json", {
        "history_id": history.history_id, "source_id": class_payload["source_id"],
        "wall_ms": history_wall_ms, "turns": turns, "usage": sum_add_usage(turns),
    })
    persisted = harness.persisted_units(scope)
    query_ids = [
        str(item["query_id"])
        for item in class_payload.get("queries", ())
    ]
    harness.write_scope_artifacts(
        scope,
        query_ids,
        persisted,
        harness._observer.snapshot() if harness._observer else {},
    )
    key_sessions = {
        seed.key: ([seed.source_session_id] if seed.source_session_id else [])
        for seed in seeds
    }
    provenance = harness.sut.provenance()
    persisted_payloads = [snapshot_value(item) for item in persisted]
    with open_memory_store_backends(allocation) as backends:
        manifest = lifecycle.seal(
            allocation,
            sut_commit=str(provenance.get("sut_commit", "")),
            adapter_contract_version=str(
                provenance.get("adapter_contract_version", "")
            ),
            unit_ids=[str(item.id) for item in persisted],
            unit_contents=[
                persisted_unit_content(item) for item in persisted_payloads
            ],
            index_manifest={
                "source_id": class_payload["source_id"],
                "history_id": history.history_id,
                "elasticsearch": list(allocation.elasticsearch.indexes),
                "milvus": list(allocation.milvus.collections),
                "redis_prefix": allocation.redis.scope_prefix,
            },
            redis_client=backends.redis_client,
            elasticsearch_client=backends.elasticsearch_client,
            milvus_client=backends.milvus_client,
        )
    _write_json(
        Path(args.artifact_root) / history_build_path(history.history_id),
        {
            "schema_version": 1,
            "history_id": history.history_id,
            "source_id": class_payload["source_id"],
            "sample_id": sample_id,
            "key2ids": snapshot_value(harness._key2ids),
            "key_sessions": key_sessions,
            "persisted_units": snapshot_value(persisted),
            "observer": (
                harness._observer.snapshot() if harness._observer else {}
            ),
            "provenance": snapshot_value(provenance),
            "allocation": snapshot_value(allocation),
            "manifest_sha256": canonical_manifest_sha256(manifest),
            "seeded_event_count": len(seeds),
            "query_ids": query_ids,
        },
    )
    return 0


def canonical_manifest_sha256(manifest: object) -> str:
    from evaluation.contracts.specs import canonical_sha256

    return canonical_sha256(manifest)


def _build_adapters(
    memory_payload: Mapping[str, Any],
    *,
    timeout_seconds: float,
) -> tuple[LLMAdapter, LLMAdapter]:
    return build_qa_adapters(
        memory_payload,
        timeout_seconds=timeout_seconds,
    )


def _inverse_units(key2ids: Mapping[str, list[str]]) -> dict[str, list[str]]:
    inverse: dict[str, list[str]] = {}
    for event_id, unit_ids in key2ids.items():
        for unit_id in unit_ids:
            inverse.setdefault(unit_id, []).append(event_id)
    for values in inverse.values():
        values.sort()
    return inverse


def _provenance_index(build: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    direct = _inverse_units(build["key2ids"])
    units = {unit["id"]: unit for unit in build["persisted_units"]}
    resolved: dict[str, tuple[str, ...]] = {}

    def resolve(uid: str, visited: frozenset[str]) -> tuple[str, ...]:
        if uid in visited:
            return ()
        if uid in resolved:
            return resolved[uid]
        unit = units.get(uid, {})
        parents = [*(unit.get("provenance") or ()), unit.get("source_ref")]
        sources = {event for parent in parents if parent
                   for event in resolve(parent, visited | {uid})}
        return tuple(sorted(sources or set(direct.get(uid, ()))))

    for uid in units.keys() | direct.keys():
        resolved[uid] = resolve(uid, frozenset())
    return resolved


def _ranked_event_sessions(
    ranked_unit_ids: list[str],
    inverse: Mapping[str, list[str]],
    key_sessions: Mapping[str, list[str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    events: list[str] = []
    sessions: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for unit_id in ranked_unit_ids:
        for event_id in inverse.get(unit_id, ()):
            if event_id in seen:
                continue
            seen.add(event_id)
            events.append(event_id)
            sessions.append(
                tuple(sorted(set(key_sessions.get(event_id, ()))))
                or (event_id,)
            )
    return tuple(events), tuple(sessions)


def _query_job(args: argparse.Namespace) -> int:
    history_payload = _read_json(args.history_artifact)
    query_payload = _read_json(args.query_artifact)
    build_payload = _read_json(
        Path(args.artifact_root) / history_build_path(str(history_payload["history"]["history_id"]))
    )
    history = history_from_mapping(history_payload["history"])
    scope = _runtime_scope(history_payload)
    query = query_from_mapping(query_payload["query"])
    job = _validate_job(args.job_file, "query_eval")
    if job.get("history_id") != history.history_id or job.get("query_id") != query.query_id:
        raise ValueError("query job does not match query artifact")
    key_sessions = {
        str(key): [str(value) for value in values]
        for key, values in build_payload["key_sessions"].items()
    }
    config, memory_payload = _load_memory_config(args.memory_config)
    harness = EvalHarness(config=config, artifact_dir=args.output_dir)
    schema_enabled = memory_payload.get("globals", {}).get("schema_temporal_enabled") is True
    extensions = temporal_extensions(query.question, enabled=schema_enabled)
    call_context = ModelCallContext.from_environment(
        query_id=query.query_id, metadata={"history_id": history.history_id}
    )
    with model_call_boundary(call_context):
        outcome = harness.sut.search(
            query.question, Context(scope=scope, extensions=extensions),
            # Dataset question time is an event anchor, not SUT transaction time.
            filters=None, as_of=None if extensions else _parse_datetime(query.question_time),
            top_k=CANONICAL_CUTOFFS[-1],
            disclosure=DisclosureLevel.L2 if schema_enabled else DisclosureLevel.L0,
            query_id=query.query_id, sample_id=scope.user,
        )
    items = outcome.result.items
    inverse = _provenance_index(build_payload)
    events_by_item = [
        tuple(sorted({event for uid in ids for event in inverse.get(uid, ())}))
        for ids in ranked_provenance_units(outcome.result)
    ]
    sessions_by_item = [
        tuple(sorted({session for event in events for session in key_sessions.get(event, ())}))
        for events in events_by_item
    ]
    from dataclasses import replace

    protocol_query = replace(
        query,
        metadata={
            **query.metadata,
            "source_id": query_payload["source_id"],
            "query_id": query.query_id,
            "question_type": query.raw_family,
        },
    )
    protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
        protocol_query,
        source_id=str(query_payload["source_id"]),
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
    for top_k in CANONICAL_CUTOFFS:
        execution = runner.execute(
            protocol_query,
            [item.content for item in items[:top_k]],
            context_session_ids=sessions_by_item[:top_k],
        )
        ranked_events = tuple(dict.fromkeys(
            event for row in events_by_item[:top_k] for event in row
        ))
        evaluation = QueryEvaluation(
        query_id=query.query_id,
        source_id=str(query_payload["source_id"]),
        history_id=history.history_id,
        canonical_family=query.canonical_family,
        raw_family=query.raw_family,
        protocol_id=execution.protocol_id,
        context_profile_id=str(query_payload["context_profile_id"]),
        feature_arm=os.getenv("CANONICAL_FEATURE_ARM", "baseline"),
        top_k=top_k,
        status="succeeded",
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
            "storage_recall_wall_ms": outcome.storage_recall_wall_ms,
            "answer_latency_ms": execution.answer_latency_ms,
            "judge_latency_ms": execution.judge_latency_ms,
            "retrieved_context_count": float(len(items[:top_k])),
            **{
                f"judge_{key}": float(value)
                for key, value in execution.judge.metadata.items()
                if isinstance(value, (int, float))
                and not isinstance(value, bool)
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
    _write_json(
        Path(args.artifact_root) / query_result_path(query.query_id),
        {
            "schema_version": 3,
            "cutoffs": rows,
        },
    )
    _write_json(
        Path(args.output_dir) / "query_execution.json",
        {
            "schema_version": 3,
            "query_id": query.query_id,
            "history_id": history.history_id,
            "extensions": extensions,
            "ranked_unit_ids": [item.unit_id for item in items],
            "ranked_items": snapshot_value(items),
            "events_by_item": events_by_item,
            "context_session_ids": sessions_by_item,
            "cutoffs": rows,
        },
    )
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Canonical evaluation job worker")
    parser.add_argument("kind", choices=("history_build", "query_eval"))
    parser.add_argument("--job-file", required=True)
    parser.add_argument("--history-artifact", required=True)
    parser.add_argument("--query-artifact")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--memory-config", required=True)
    parser.add_argument("--run-store", default=os.getenv("RUN_STORE", ""))
    parser.add_argument("--run-id", default=os.getenv("RUN_ID", ""))
    parser.add_argument(
        "--method-fingerprint",
        default=os.getenv("METHOD_FINGERPRINT", ""),
    )
    parser.add_argument(
        "--attempt",
        default=os.getenv("ATTEMPT_ID", "1"),
    )
    args = parser.parse_args()
    if not args.run_store or not args.run_id or not args.method_fingerprint:
        parser.error("run-store, run-id, and method-fingerprint are required")
    if args.kind == "query_eval" and not args.query_artifact:
        parser.error("query_eval requires --query-artifact")
    return args


def _cleanup_failed_job(args, *, outcome_status, failure_class):
    if args.kind != "history_build":
        return {"attempted": False, "results": []}
    try:
        payload = _read_json(args.history_artifact)
        sample_id = int(payload["sample_id"])
        from evaluation.storage.artifact_store import ArtifactStore
        from evaluation.storage.run_store import RunStore

        lifecycle = MemoryStoreLifecycle(
            RunStore(Path(args.run_store).resolve()),
            ArtifactStore(Path(args.artifact_root).resolve()),
        )
        results = lifecycle.cleanup_failed_attempt(
            run_id=args.run_id,
            sample_id=sample_id,
            sample_attempt=int(args.attempt),
            outcome_status=outcome_status,
            failure_class=failure_class,
            backend_factory=open_memory_store_backends,
        )
        return {
            "attempted": True,
            "results": [snapshot_value(item) for item in results],
        }
    except Exception as exc:
        return {
            "attempted": True,
            "results": [],
            "error_type": type(exc).__name__,
            "error": str(exc)[:1000],
        }


def main() -> int:
    args = _parse_args()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        if args.kind == "history_build":
            return _history_job(args)
        return _query_job(args)
    except ContentPolicyRejected as exc:
        cleanup = _cleanup_failed_job(
            args,
            outcome_status="blocked",
            failure_class="content_policy",
        )
        _write_json(
            output_dir / "outcome.json",
            {
                "status": "blocked",
                "failure_class": "content_policy",
                "error": str(exc)[:2000],
                "memory_store_cleanup": cleanup,
            },
        )
        return 86
    except Exception as exc:
        cleanup = _cleanup_failed_job(
            args,
            outcome_status="failed",
            failure_class=type(exc).__name__,
        )
        _write_json(
            output_dir / "outcome.json",
            {
                "status": "failed",
                "failure_class": type(exc).__name__,
                "error": str(exc)[:4000],
                "traceback": traceback.format_exc()[-12000:],
                "memory_store_cleanup": cleanup,
            },
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
