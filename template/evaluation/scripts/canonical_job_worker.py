#!/usr/bin/env python3
"""Execute one canonical history-build or query-evaluation subprocess job."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Mapping

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from jiuwen_memory.common.type_def import Context, Scope
from jiuwen_memory.retrieval.types import DisclosureLevel
from jiuwen_memory.config.config import Config

from evaluation.contracts.benchmark import QueryCase
from evaluation.contracts.specs import canonical_sha256
from evaluation.contracts.sut import (
    AddRequest,
    BuildState,
    SUTScope,
    SearchRequest,
)
from evaluation.control.sut_config import (
    EvaluatorComparisonConfig,
    SUTRuntimeConfig,
    load_evaluator_config,
    load_sut_config,
)
from evaluation.control.canonical_launcher import (
    history_build_path,
    history_from_mapping,
    history_query_index_path,
    query_from_mapping,
    query_result_path,
    retrieval_snapshot_path,
)
from evaluation.control.memory_store_lifecycle import (
    MemoryStoreLifecycle,
    allocation_from_environment,
    allocation_from_mapping,
    apply_allocation_to_environment,
)
from evaluation.control.memory_store_reuse import (
    READONLY_REUSE_PURPOSE,
    persisted_unit_content,
    resolve_canonical_history_store_reuse,
    restore_source_scope,
    verify_memory_store_allocation,
)
from evaluation.control.jiuwen_config import load_jiuwen_config
from evaluation.core.harness import EvalHarness
from evaluation.core.types import MemorySeed
from evaluation.metrics.add_usage import collect_add_usage, sum_add_usage
from evaluation.metrics.context_tokens import count_context_tokens
from evaluation.metrics.evaluation_report import CANONICAL_CUTOFFS, QueryEvaluation
from evaluation.model_access.common_call import (
    ContentPolicyRejected, ModelCallContext, model_call_boundary, append_audit,
)
from evaluation.model_access.llm_adapter import LLMAdapter
from evaluation.model_access.qa_adapter_factory import build_qa_adapters
from evaluation.model_access.task_protocol_runner import TaskProtocolRunner
from evaluation.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from evaluation.sut.backend_clients import open_memory_store_backends
from evaluation.sut.factory import build_memory_sut
from evaluation.sut.observer import snapshot_value
from evaluation.sut.schema_temporal import method_query_extensions, ranked_provenance_units
from evaluation.sut.message_visibility import question_message_filter


def _read_json(path: str | Path) -> Mapping[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"expected JSON object: {path}")
    return payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_comparison_configs(
    args: argparse.Namespace,
) -> tuple[SUTRuntimeConfig | None, EvaluatorComparisonConfig | None]:
    sut_path = getattr(args, "sut_config", None)
    evaluator_path = getattr(args, "evaluator_config", None)
    sut_config = load_sut_config(sut_path) if sut_path else None
    evaluator_config = (
        load_evaluator_config(evaluator_path) if evaluator_path else None
    )
    if (sut_config is None) != (evaluator_config is None):
        raise ValueError(
            "sut-config and evaluator-config must be supplied together"
        )
    return sut_config, evaluator_config


def _top_ns(config: EvaluatorComparisonConfig | None) -> tuple[int, ...]:
    return config.top_ns if config is not None else CANONICAL_CUTOFFS


_RUNNING_METRICS_FLUSH_TURNS = 50
_RUNNING_METRICS_FLUSH_SECONDS = 5.0


def _write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    fsync: bool = True,
    indent: int | None = 2,
    already_snapshotted: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    data = payload if already_snapshotted else snapshot_value(payload)
    with temporary.open("w", encoding="utf-8") as handle:
        if indent is None:
            json.dump(
                data,
                handle,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            json.dump(data, handle, ensure_ascii=False, indent=indent)
        handle.write("\n")
        handle.flush()
        if fsync:
            os.fsync(handle.fileno())
    os.replace(temporary, path)


def _should_flush_running_metrics(
    turn_count: int, last_flush_at: float, now: float
) -> bool:
    return (
        turn_count == 1
        or turn_count % _RUNNING_METRICS_FLUSH_TURNS == 0
        or (now - last_flush_at) >= _RUNNING_METRICS_FLUSH_SECONDS
    )


def _is_elasticsearch_not_found(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) == 404:
        return True
    info = getattr(exc, "info", None)
    return isinstance(info, Mapping) and info.get("status") == 404


def _refresh_elasticsearch_indexes(
    client: Any, indexes: tuple[str, ...] | list[str]
) -> list[str]:
    """Flush pending ES refresh='false' writes once before seal() and query_eval."""
    indices = getattr(client, "indices", None)
    refresh = getattr(indices, "refresh", None)
    if not callable(refresh):
        return []
    exists = getattr(indices, "exists", None)
    refreshed: list[str] = []
    for index_name in indexes:
        if not index_name:
            continue
        if callable(exists):
            try:
                if not exists(index=index_name):
                    continue
            except Exception as exc:
                if _is_elasticsearch_not_found(exc):
                    continue
                raise
        try:
            refresh(index=index_name)
        except Exception as exc:
            if _is_elasticsearch_not_found(exc):
                continue
            raise
        refreshed.append(index_name)
    return refreshed


def _set_milvus_strong_consistency(spec: Any) -> None:
    if not isinstance(spec, dict):
        return
    target = spec.get("target")
    params = spec.get("params")
    if target == "milvus":
        if not isinstance(params, dict):
            params = {}
            spec["params"] = params
        params["consistency_level"] = "Strong"
        return
    if target == "shard_routed" and isinstance(params, dict):
        for nested_key in ("inner", "table_template"):
            _set_milvus_strong_consistency(params.get(nested_key))
        shards = params.get("shards")
        if isinstance(shards, dict):
            for shard_spec in shards.values():
                _set_milvus_strong_consistency(shard_spec)
        elif isinstance(shards, list):
            for shard_spec in shards:
                _set_milvus_strong_consistency(shard_spec)


def _query_read_config_payload(memory_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Force Strong Milvus reads in fresh query_eval subprocesses (session_ts=0)."""
    from copy import deepcopy

    payload = deepcopy(dict(memory_payload))
    globals_cfg = payload.get("globals")
    if isinstance(globals_cfg, dict):
        globals_cfg.pop("add_infer", None)
    vector_stores = payload.get("vector_store")
    if isinstance(vector_stores, dict):
        for store_spec in vector_stores.values():
            _set_milvus_strong_consistency(store_spec)
    return payload


def _with_strong_milvus_config(
    config: Any, memory_payload: Mapping[str, Any]
) -> Any:
    if isinstance(config, Config):
        return Config.from_dict(_query_read_config_payload(memory_payload))
    return config


def _load_memory_config(path: str | Path) -> tuple[Config, Mapping[str, Any]]:
    config, payload, _arm = load_jiuwen_config(path)
    return config, payload


DATELESS_OBSERVATION_DATE = "2024-01-01"
_EXTRA_DATE_FORMATS = (
    "%B-%d-%Y",
    "%b-%d-%Y",
    "%Y/%m/%d",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
)


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in _EXTRA_DATE_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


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
    *,
    infer: bool,
) -> list[MemorySeed]:
    if type(infer) is not bool:
        raise ValueError("history add infer must be a boolean")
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
            if key not in {"infer", "middle", "middle_interval", "procedural"}
        }
        occurred_at = _parse_datetime(event.timestamp)
        metadata.update(
            {
                "session_id": event.session_id,
                "turn_id": event.turn_id,
                "role": event.role,
                "infer": infer,
            }
        )
        if not str(metadata.get("observation_date") or "").strip():
            metadata["observation_date"] = (
                occurred_at.date().isoformat()
                if occurred_at is not None
                else DATELESS_OBSERVATION_DATE
            )
        seeds.append(
            MemorySeed(
                key=event.event_id,
                content=event.content,
                scope=scope,
                tags=[event.session_id],
                metadata=metadata,
                occurred_at=occurred_at,
                source_session_id=event.session_id,
                answer_session_ids=answer_sessions,
                question_type=str(
                    history.metadata.get("question_type", "")
                ),
            )
        )
    return seeds


def _http_sut_scope(
    *,
    run_id: str,
    history_id: str,
    method_fingerprint: str,
    deployment_id: str,
    attempt: int,
) -> SUTScope:
    store_id = canonical_sha256(
        {
            "schema_version": 1,
            "run_id": run_id,
            "history_id": history_id,
            "attempt": attempt,
        }
    )
    return SUTScope(
        run_id=run_id,
        history_id=history_id,
        store_id=store_id,
        store_attempt=attempt,
        method_fingerprint=method_fingerprint,
        deployment_id=deployment_id,
    )


def _wait_for_sut_completion(
    client,
    store_id: str,
    *,
    timeout_seconds: float,
) -> Any:
    deadline = time.monotonic() + timeout_seconds
    while True:
        status = client.status(store_id)
        if status.build_state is BuildState.UNCERTAIN:
            raise RuntimeError("memory SUT has an uncertain operation; refusing automatic retry")
        if status.terminal:
            return status
        if time.monotonic() >= deadline:
            raise TimeoutError("memory SUT build did not reach completion")
        time.sleep(min(1.0, max(0.05, timeout_seconds - (deadline - time.monotonic()))))


def _usage_from_sut_observations(
    observations: Any,
) -> dict[str, Any]:
    totals: dict[str, dict[str, dict[str, int]]] = {}
    for observation in observations:
        row = snapshot_value(observation)
        if not isinstance(row, Mapping):
            continue
        if row.get("usage_status") == "not_applicable":
            continue
        stage = str(row.get("work_kind", "unknown"))
        usage = row.get("usage") or {}
        if not isinstance(usage, Mapping):
            continue
        origin = (
            "cache"
            if str(row.get("usage_status", "")).lower() == "cache"
            else "upstream"
        )
        counts = totals.setdefault(
            stage,
            {
                "cache": {
                    "attempts": 0,
                    "retries": 0,
                    "missing_usage": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                },
                "upstream": {
                    "attempts": 0,
                    "retries": 0,
                    "missing_usage": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                },
            },
        )[origin]
        counts["attempts"] += 1
        counts["retries"] += int(row.get("metadata", {}).get("attempt", 1) > 1)
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        total = usage.get("total_tokens")
        if type(prompt) is not int or type(completion) is not int:
            counts["missing_usage"] += 1
            continue
        counts["prompt_tokens"] += prompt
        counts["completion_tokens"] += completion
        counts["total_tokens"] += (
            total if type(total) is int else prompt + completion
        )
    return totals


def _sut_usage_metrics(usage: Mapping[str, Any]) -> dict[str, float]:
    totals = {
        "attempts": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "missing_usage": 0,
    }
    for stages in usage.values():
        if not isinstance(stages, Mapping):
            continue
        for counts in stages.values():
            if not isinstance(counts, Mapping):
                continue
            for name in totals:
                value = counts.get(name, 0)
                if type(value) is int:
                    totals[name] += value
    return {
        f"sut_{name}": float(value)
        for name, value in totals.items()
    }


def _record_sut_query_audit(observations, audit_path: Path, *, query_id: str, run_id: str) -> None:
    recorded = set()
    if audit_path.is_file():
        for line in audit_path.read_text().splitlines():
            if line.strip():
                recorded.add(json.loads(line).get("observation_id"))
    for observation in observations:
        if (
            observation.query_id != query_id
            or observation.usage_status == "not_applicable"
            or observation.observation_id in recorded
        ):
            continue
        append_audit({
            "event": "model_call_attempt", "query_id": query_id, "run_id": run_id,
            "stage": observation.work_kind, "status": observation.state,
            "elapsed_ms": observation.duration_ms, "usage": dict(observation.usage),
            "cache_status": observation.metadata.get("cache_status", "bypass"),
            "observation_id": observation.observation_id,
            "logical_request_id": observation.metadata.get("logical_request_id", observation.observation_id),
            "business_attempt_id": observation.observation_id,
            "attempt": observation.metadata.get("attempt", 1), "model": observation.metadata.get("model"),
        }, audit_path)
        recorded.add(observation.observation_id)


def _history_job_http(
    args: argparse.Namespace,
    *,
    class_payload: Mapping[str, Any],
    history: Any,
    scope: Any,
    sample_id: int,
    output_dir: Path,
    sut_config: SUTRuntimeConfig,
) -> int:
    client = build_memory_sut(sut_config)
    sut_scope = _http_sut_scope(
        run_id=args.run_id,
        history_id=history.history_id,
        method_fingerprint=args.method_fingerprint,
        deployment_id=os.getenv("DEPLOYMENT_ID", args.run_id),
        attempt=int(args.attempt),
    )
    turns: list[dict[str, Any]] = []
    history_started = perf_counter()
    last_metrics_flush = history_started
    _write_json(
        output_dir / "add_metrics.json",
        {
            "history_id": history.history_id,
            "source_id": class_payload["source_id"],
            "status": "running",
            "wall_ms": 0.0,
            "turns": [],
            "usage": {},
        },
        fsync=False,
        indent=None,
    )
    client.create(sut_scope)
    history_payload_sha256 = canonical_sha256(history)
    for event in history.events:
        request_id = canonical_sha256(
            {
                "schema_version": 1,
                "store_id": sut_scope.store_id,
                "event_id": event.event_id,
            }
        )
        started = perf_counter()
        receipt = client.add(
            AddRequest(
                scope=sut_scope,
                request_id=request_id,
                event=event,
                history_payload_sha256=history_payload_sha256,
            )
        )
        turns.append(
            {
                "event_id": event.event_id,
                "session_id": event.session_id,
                "turn_id": event.turn_id,
                "wall_ms": (perf_counter() - started) * 1000.0,
                "accepted": receipt.accepted,
                "operation_id": receipt.operation_id,
                "state": receipt.state,
                "native_ids": list(receipt.native_ids),
                "usage": {},
            }
        )
        now = perf_counter()
        if not receipt.accepted or _should_flush_running_metrics(
            len(turns), last_metrics_flush, now
        ):
            _write_json(
                output_dir / "add_metrics.json",
                {
                    "history_id": history.history_id,
                    "source_id": class_payload["source_id"],
                    "status": "running",
                    "wall_ms": (now - history_started) * 1000.0,
                    "turns": turns,
                    "usage": {},
                },
                fsync=False,
                indent=None,
            )
            last_metrics_flush = now
        if not receipt.accepted:
            raise RuntimeError(
                f"memory SUT rejected event {event.event_id}: {receipt.state}"
            )
    client.seal(sut_scope.store_id)
    status = _wait_for_sut_completion(
        client,
        sut_scope.store_id,
        timeout_seconds=float(
            os.getenv(
                "MEMORY_SUT_BUILD_TIMEOUT_SECONDS",
                os.getenv("CANONICAL_SUT_BUILD_TIMEOUT_SECONDS", "43200"),
            )
        ),
    )
    if not status.observation_complete or status.completed_operations != len(history.events):
        raise RuntimeError("memory SUT completion evidence is incomplete")
    observations = client.read_observations(sut_scope.store_id, watermark=status.observation_watermark)
    for turn in turns:
        operation_observations = tuple(item for item in observations if item.operation_id == turn["operation_id"])
        turn["usage"] = _usage_from_sut_observations(operation_observations)
        turn["completed_wall_ms"] = sum(item.duration_ms or 0 for item in operation_observations if item.work_kind == "native_operation")
    deferred = tuple(item for item in observations if item.operation_id not in {turn["operation_id"] for turn in turns})
    deferred_usage = _usage_from_sut_observations(deferred)
    history_wall_ms = (perf_counter() - history_started) * 1000.0
    observed_usage = _usage_from_sut_observations(observations)
    add_payload = {
        "history_id": history.history_id,
        "source_id": class_payload["source_id"],
        "status": status.build_state.value,
        "wall_ms": history_wall_ms,
        "turns": turns,
        "usage": observed_usage,
        "store_status": snapshot_value(status),
        "observations": snapshot_value(observations),
        "deferred_build_usage": deferred_usage,
        "deferred_build_wall_ms": sum(item.duration_ms or 0 for item in deferred if item.work_kind == "native_operation"),
    }
    _write_json(output_dir / "add_metrics.json", add_payload)
    if status.build_state is BuildState.FAILED:
        raise RuntimeError("memory SUT build failed")
    query_ids = [
        str(item["query_id"])
        for item in class_payload.get("queries", ())
    ]
    _write_json(
        Path(args.artifact_root) / history_build_path(history.history_id),
        {
            "schema_version": 2,
            "history_id": history.history_id,
            "source_id": class_payload["source_id"],
            "sample_id": sample_id,
            "runtime_scope": snapshot_value(scope),
            "sut_scope": snapshot_value(sut_scope),
            "sut_spec": snapshot_value(sut_config.spec),
            "key2ids": {},
            "key_sessions": {
                event.event_id: [event.session_id] if event.session_id else []
                for event in history.events
            },
            "persisted_units": [],
            "native_receipts": turns,
            "store_status": snapshot_value(status),
            "observations": snapshot_value(observations),
            "usage": observed_usage,
            "seeded_event_count": len(history.events),
            "query_ids": query_ids,
        },
    )
    client.close()
    return 0


def _history_job(args: argparse.Namespace) -> int:
    class_payload = _read_json(args.history_artifact)
    history = history_from_mapping(class_payload["history"])
    job = _validate_job(args.job_file, "history_build")
    if job.get("history_id") != history.history_id:
        raise ValueError("history job does not match history artifact")
    scope = _runtime_scope(class_payload)
    sample_id = int(class_payload["sample_id"])
    artifact_store_root = Path(args.artifact_root).resolve()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    sut_config, _evaluator_config = _load_comparison_configs(args)
    if sut_config is not None and sut_config.spec.kind != "jiuwen":
        history_started = perf_counter()
        try:
            return _history_job_http(
                args,
                class_payload=class_payload,
                history=history,
                scope=scope,
                sample_id=sample_id,
                output_dir=output_dir,
                sut_config=sut_config,
            )
        except Exception:
            metrics_path = output_dir / "add_metrics.json"
            if metrics_path.is_file():
                metrics = dict(_read_json(metrics_path))
                try:
                    client = build_memory_sut(sut_config)
                    sut_scope = _http_sut_scope(
                        run_id=args.run_id,
                        history_id=history.history_id,
                        method_fingerprint=args.method_fingerprint,
                        deployment_id=os.getenv(
                            "DEPLOYMENT_ID", args.run_id
                        ),
                        attempt=int(args.attempt),
                    )
                    status = client.status(sut_scope.store_id)
                    observations = client.read_observations(sut_scope.store_id, watermark=status.observation_watermark)
                    client.close()
                    metrics["usage"] = _usage_from_sut_observations(
                        observations
                    )
                    metrics["observations"] = snapshot_value(observations)
                except Exception:
                    pass
                metrics["status"] = "failed"
                metrics["wall_ms"] = (perf_counter() - history_started) * 1000.0
                _write_json(metrics_path, metrics)
            raise
    config, memory_payload, arm = load_jiuwen_config(args.memory_config)
    if arm == "jiuwen-st-rewrite":
        return _history_reuse_job(
            args,
            class_payload=class_payload,
            history=history,
            sample_id=sample_id,
            output_dir=output_dir,
        )
    seeds = _seeds_from_history(class_payload, scope, infer=memory_payload["globals"]["add_infer"])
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
    last_metrics_flush = started
    turns: list[dict[str, Any]] = []

    def record_turn(seed: MemorySeed, wall_ms: float) -> None:
        nonlocal last_metrics_flush
        turns.append(
            {
                "event_id": seed.key,
                "session_id": seed.source_session_id,
                "turn_id": seed.metadata["turn_id"],
                "wall_ms": wall_ms,
                "usage": {},
            }
        )
        now = perf_counter()
        if _should_flush_running_metrics(len(turns), last_metrics_flush, now):
            _write_json(
                output_dir / "add_metrics.json",
                {
                    "history_id": history.history_id,
                    "source_id": class_payload["source_id"],
                    "status": "running",
                    "wall_ms": (now - started) * 1000.0,
                    "turns": turns,
                    "usage": {},
                },
                fsync=False,
                indent=None,
            )
            last_metrics_flush = now

    try:
        add_wall_ms = harness.ingest(seeds, on_turn=record_turn)
    except Exception:
        usage = collect_add_usage(
            output_dir / "api_audit.jsonl",
            {seed.key for seed in seeds},
        )
        for turn in turns:
            turn["usage"] = usage.get(turn["event_id"], {})
        _write_json(
            output_dir / "add_metrics.json",
            {
                "history_id": history.history_id,
                "source_id": class_payload["source_id"],
                "status": "failed",
                "wall_ms": (perf_counter() - started) * 1000.0,
                "turns": turns,
                "usage": sum_add_usage(turns),
            },
        )
        raise
    history_wall_ms = (perf_counter() - started) * 1000
    usage = collect_add_usage(output_dir / "api_audit.jsonl", set(add_wall_ms))
    for turn in turns:
        turn["usage"] = usage.get(turn["event_id"], {})
    _write_json(output_dir / "add_metrics.json", {
        "history_id": history.history_id, "source_id": class_payload["source_id"],
        "status": "completed", "wall_ms": history_wall_ms,
        "turns": turns, "usage": sum_add_usage(turns),
    })
    persisted = harness.persisted_units(scope)
    observer_snapshot = harness._observer.snapshot() if harness._observer else {}
    query_ids = [
        str(item["query_id"])
        for item in class_payload.get("queries", ())
    ]
    harness.write_scope_artifacts(
        scope,
        query_ids,
        persisted,
        observer_snapshot,
    )
    key_sessions = {
        seed.key: ([seed.source_session_id] if seed.source_session_id else [])
        for seed in seeds
    }
    provenance = harness.sut.provenance()
    persisted_payloads = [snapshot_value(item) for item in persisted]
    key2ids_snapshot = snapshot_value(harness._key2ids)
    provenance_snapshot = snapshot_value(provenance)
    allocation_snapshot = snapshot_value(allocation)
    with open_memory_store_backends(allocation) as backends:
        _refresh_elasticsearch_indexes(
            backends.elasticsearch_client,
            allocation.elasticsearch.indexes,
        )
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
    artifact_root = Path(args.artifact_root)
    _write_json(
        artifact_root / history_build_path(history.history_id),
        {
            "schema_version": 2,
            "history_id": history.history_id,
            "source_id": class_payload["source_id"],
            "sample_id": sample_id,
            "key2ids": key2ids_snapshot,
            "key_sessions": key_sessions,
            "persisted_units": persisted_payloads,
            "observer": observer_snapshot,
            "provenance": provenance_snapshot,
            "allocation": allocation_snapshot,
            "manifest_sha256": canonical_manifest_sha256(manifest),
            "add_infer": memory_payload["globals"]["add_infer"],
            "seeded_event_count": len(seeds),
            "query_ids": query_ids,
        },
        indent=None,
        already_snapshotted=True,
    )
    _write_json(
        artifact_root / history_query_index_path(history.history_id),
        _build_query_index_payload(
            history.history_id,
            key_sessions=key_sessions,
            key2ids=key2ids_snapshot,
            persisted_payloads=persisted_payloads,
        ),
        indent=None,
        already_snapshotted=True,
    )
    return 0


def _history_reuse_job(
    args: argparse.Namespace,
    *,
    class_payload: Mapping[str, Any],
    history: Any,
    sample_id: int,
    output_dir: Path,
) -> int:
    source_root = getattr(args, "reuse_result_root", None)
    source_run_id = getattr(args, "reuse_run_id", None)
    if not source_root or not source_run_id:
        raise ValueError(
            "jiuwen-st-rewrite requires --reuse-result-root and --reuse-run-id"
        )
    reuse = resolve_canonical_history_store_reuse(
        source_root,
        source_run_id=source_run_id,
        history_id=history.history_id,
        expected_history_sha256=canonical_sha256(history),
        sut_commit=os.environ.get("SUT_COMMIT", ""),
    )
    apply_allocation_to_environment(reuse.allocation)
    live_measurements = verify_memory_store_allocation(
        reuse.allocation, open_memory_store_backends
    )

    from evaluation.storage.artifact_store import ArtifactStore
    from evaluation.storage.run_store import RunStore

    run_store = RunStore(Path(args.run_store).resolve())
    run_store.add_memory_store_reference(
        reuse.memory_store_id,
        args.run_id,
        READONLY_REUSE_PURPOSE,
        active=True,
    )
    build_payload = {
        **dict(reuse.build_payload),
        "schema_version": 3,
        "build_mode": "readonly_reuse",
        "query_ids": [
            str(item["query_id"])
            for item in class_payload.get("queries", ())
        ],
        "reuse": reuse.evidence(live_measurements),
    }
    _write_json(
        Path(args.artifact_root) / history_build_path(history.history_id),
        build_payload,
    )
    add_metrics = {
        "history_id": history.history_id,
        "source_id": class_payload["source_id"],
        "status": "reused",
        "wall_ms": None,
        "turns": [],
        "usage": {},
        "inherited_source": dict(reuse.source_add_metrics),
        "reuse": build_payload["reuse"],
    }
    _write_json(output_dir / "add_metrics.json", add_metrics)
    _write_json(
        output_dir / "reuse.json",
        {
            "schema_version": 1,
            "run_id": args.run_id,
            "history_id": history.history_id,
            "sample_id": sample_id,
            **build_payload["reuse"],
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
    precomputed = build.get("provenance_index")
    if isinstance(precomputed, Mapping):
        return {
            str(uid): tuple(str(ev) for ev in events)
            for uid, events in precomputed.items()
            if isinstance(events, (list, tuple))
        }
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


def _compact_unit_metadata(unit: Mapping[str, Any]) -> dict[str, str]:
    uid = str(unit.get("id") or "")
    segments = unit.get("segments")
    content_parts = [
        str(seg.get("content") or "").strip()
        for seg in (segments if isinstance(segments, (list, tuple)) else ())
        if isinstance(seg, Mapping) and str(seg.get("content") or "").strip()
    ]
    content = " ".join(content_parts).strip()
    if len(content) > 400:
        content = content[:399].rstrip() + "…"
    temporal = unit.get("temporal") if isinstance(unit.get("temporal"), Mapping) else {}
    sys_meta = (
        unit.get("system_metadata")
        if isinstance(unit.get("system_metadata"), Mapping)
        else {}
    )
    ts = str(
        temporal.get("t_event")
        or temporal.get("t_message")
        or sys_meta.get("timestamp")
        or ""
    )
    return {
        "unit_id": uid,
        "content": content,
        "timestamp": ts,
        "speaker": str(sys_meta.get("speaker") or ""),
        "session_id": str(sys_meta.get("session_id") or ""),
        "turn_id": str(sys_meta.get("turn_id") or ""),
    }


def _build_query_index_payload(
    history_id: str,
    *,
    key_sessions: Mapping[str, list[str]],
    key2ids: Mapping[str, list[str]],
    persisted_payloads: list[dict[str, Any]],
) -> dict[str, Any]:
    provenance = _provenance_index(
        {"key2ids": key2ids, "persisted_units": persisted_payloads}
    )
    units_by_id: dict[str, dict[str, str]] = {}
    for unit in persisted_payloads:
        if not isinstance(unit, Mapping):
            continue
        uid = str(unit.get("id") or "")
        if uid:
            units_by_id[uid] = _compact_unit_metadata(unit)
    return {
        "schema_version": 1,
        "history_id": history_id,
        "key_sessions": dict(key_sessions),
        "provenance_index": {uid: list(events) for uid, events in provenance.items()},
        "units_by_id": units_by_id,
    }


def _load_query_build_payload(
    artifact_root: Path,
    history_id: str,
    *,
    allow_index: bool = True,
) -> Mapping[str, Any]:
    if allow_index:
        index_path = artifact_root / history_query_index_path(history_id)
        if index_path.is_file():
            return _read_json(index_path)
    return _read_json(artifact_root / history_build_path(history_id))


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


def _collect_query_usage(
    path: Path,
    query_id: str,
    *,
    start_offset: int = 0,
) -> dict[str, Any]:
    def empty_bucket() -> dict[str, Any]:
        return {
            "usage_observed": False,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "upstream_prompt_tokens": 0,
            "upstream_completion_tokens": 0,
            "upstream_total_tokens": 0,
            "upstream_requests": 0,
            "attempts": 0,
            "failures": 0,
            "missing_usage": 0,
            "latency_ms_sum": 0.0,
            "latency_ms_max": 0.0,
            "upstream_latency_ms_sum": 0.0,
            "upstream_latency_ms_max": 0.0,
            "upstream_latency_count": 0,
            "cache": {"hit": 0, "miss": 0, "bypass": 0, "unknown": 0},
        }

    result = {
        **empty_bucket(),
        "by_stage": {},
    }
    if not path.is_file():
        return result
    with path.open(encoding="utf-8") as handle:
        handle.seek(start_offset)
        lines = handle.readlines()
    for line in lines:
        if not line.strip():
            continue
        row = json.loads(line)
        if (
            row.get("event") != "model_call_attempt"
            or str(row.get("query_id", "")) != query_id
        ):
            continue
        stage = str(row.get("stage", "") or "unknown")
        targets = [
            result,
            result["by_stage"].setdefault(stage, empty_bucket()),
        ]
        for target in targets:
            target["usage_observed"] = True
            target["attempts"] += 1
            if row.get("status") not in {None, "success", "succeeded"}:
                target["failures"] += 1
            cache_status = str(row.get("cache_status", "unknown"))
            if cache_status not in target["cache"]:
                cache_status = "unknown"
            target["cache"][cache_status] += 1
            if cache_status != "hit":
                target["upstream_requests"] += 1
            latency = row.get("elapsed_ms")
            if isinstance(latency, (int, float)) and not isinstance(
                latency, bool
            ):
                target["latency_ms_sum"] += float(latency)
                target["latency_ms_max"] = max(
                    target["latency_ms_max"], float(latency)
                )
                if cache_status != "hit":
                    target["upstream_latency_ms_sum"] += float(latency)
                    target["upstream_latency_ms_max"] = max(
                        target["upstream_latency_ms_max"], float(latency)
                    )
                    target["upstream_latency_count"] += 1
        usage = row.get("usage") or {}
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        if type(prompt) is not int or type(completion) is not int:
            for target in targets:
                target["missing_usage"] += 1
            continue
        total = usage.get("total_tokens")
        if type(total) is not int:
            total = prompt + completion
        for target in targets:
            target["prompt_tokens"] += prompt
            target["completion_tokens"] += completion
            target["total_tokens"] += total
            if cache_status != "hit":
                target["upstream_prompt_tokens"] += prompt
                target["upstream_completion_tokens"] += completion
                target["upstream_total_tokens"] += total
    return result


def _write_query_state(
    args: argparse.Namespace,
    *,
    query: QueryCase,
    history: Any,
    extensions: Mapping[str, Any],
    rows: Mapping[str, Any],
) -> None:
    payload = {
        "schema_version": 4,
        "query_id": query.query_id,
        "history_id": history.history_id,
        "extensions": snapshot_value(extensions),
        "cutoffs": snapshot_value(rows),
    }
    _write_json(
        Path(args.artifact_root) / query_result_path(query.query_id),
        payload,
    )
    _write_json(Path(args.output_dir) / "query_execution.json", payload)


def _query_evaluation(
    *,
    query: QueryCase,
    query_payload: Mapping[str, Any],
    history: Any,
    top_k: int,
    retrieval_status: str,
    qa_status: str,
    protocol_id: str,
    provenance_status: str = "supported",
    ranked_events: tuple[str, ...] = (),
    events_by_item: tuple[tuple[str, ...], ...] = (),
    sessions_by_item: tuple[tuple[str, ...], ...] = (),
    execution: Any | None = None,
    usage: Mapping[str, Any] | None = None,
    metrics: Mapping[str, float] | None = None,
) -> QueryEvaluation:
    usage = usage or {}
    succeeded = retrieval_status == "succeeded" and qa_status == "succeeded"
    cache_status = "unknown" if execution is None else execution.cache_status
    if cache_status == "hit" and usage.get("upstream_requests", 0):
        cache_status = "miss" if usage.get("cache", {}).get("miss", 0) else "bypass"
    return QueryEvaluation(
        query_id=query.query_id,
        source_id=str(query_payload["source_id"]),
        history_id=history.history_id,
        canonical_family=query.canonical_family,
        raw_family=query.raw_family,
        protocol_id=protocol_id,
        context_profile_id=str(query_payload["context_profile_id"]),
        feature_arm=os.getenv("CANONICAL_FEATURE_ARM", "baseline"),
        top_k=top_k,
        status="succeeded" if succeeded else "failed",
        retrieval_status=retrieval_status,
        qa_status=qa_status,
        provenance_status=provenance_status,
        usage_observed=bool(usage.get("usage_observed", False)),
        ranked_event_ids=ranked_events,
        relevant_event_ids=query.evidence_event_ids,
        events_by_item=events_by_item if retrieval_status == "succeeded" else None,
        sessions_by_item=sessions_by_item if retrieval_status == "succeeded" else None,
        gold_session_ids=query.answer_session_ids,
        judge_score=None if execution is None else execution.judge.score,
        judge_passed=None if execution is None else execution.judge.passed,
        primary_metric_name=(
            "" if execution is None else execution.judge.primary_metric_name
        ),
        primary_metric_value=(
            None if execution is None else execution.judge.primary_metric_value
        ),
        cache_status=cache_status,
        prompt_tokens=int(usage.get("prompt_tokens", 0)),
        completion_tokens=int(usage.get("completion_tokens", 0)),
        upstream_requests=int(usage.get("upstream_requests", 0)),
        latency_ms=None,
        metrics=dict(metrics or {}),
    )


def _query_job(args: argparse.Namespace) -> int:
    history_payload = _read_json(args.history_artifact)
    query_payload = _read_json(args.query_artifact)
    sut_config, evaluator_config = _load_comparison_configs(args)
    use_query_index = (
        (sut_config is None or sut_config.spec.kind == "jiuwen")
        and not getattr(args, "reuse_result_root", None)
    )
    build_payload = _load_query_build_payload(
        Path(args.artifact_root),
        str(history_payload["history"]["history_id"]),
        allow_index=use_query_index,
    )
    history = history_from_mapping(history_payload["history"])
    scope = _runtime_scope(history_payload)
    query = query_from_mapping(query_payload["query"])
    job = _validate_job(args.job_file, "query_eval")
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
    config, memory_payload = _load_memory_config(args.memory_config)
    config = _with_strong_milvus_config(config, memory_payload)
    settings = memory_payload.get("globals", {})
    schema_enabled = settings.get("schema_temporal_enabled") is True
    extensions = method_query_extensions(query.question, settings)
    call_context = ModelCallContext.from_environment(
        query_id=query.query_id, metadata={"history_id": history.history_id}
    )
    inverse = _provenance_index(build_payload)
    top_ns = _top_ns(evaluator_config)
    if evaluator_config is not None:
        configured_model = os.getenv("ANSWER_JUDGE_MODEL", "")
        if (
            evaluator_config.answer_model != configured_model
            or evaluator_config.judge_model != configured_model
        ):
            raise ValueError(
                "evaluator Answer/Judge models must match ANSWER_JUDGE_MODEL"
            )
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
    harness = None
    http_client = None
    if sut_config is None or sut_config.spec.kind == "jiuwen":
        harness = EvalHarness(config=config, artifact_dir=args.output_dir)
    else:
        http_client = build_memory_sut(sut_config)
        if build_payload.get("sut_scope") != snapshot_value(
            _http_sut_scope(
                run_id=args.run_id,
                history_id=history.history_id,
                method_fingerprint=args.method_fingerprint,
                deployment_id=os.getenv("DEPLOYMENT_ID", args.run_id),
                attempt=int(args.attempt),
            )
        ):
            raise ValueError("query SUT scope differs from sealed history store")

    rows: dict[str, Any] = {}
    errors: list[str] = []
    http_observation_cursor = 0
    try:
        for top_k in top_ns:
            audit_path = Path(args.output_dir) / "api_audit.jsonl"
            query_audit_offset = (
                audit_path.stat().st_size if audit_path.is_file() else 0
            )
            try:
                if http_client is not None:
                    search_result = http_client.search(
                        SearchRequest(
                            store_id=build_payload["sut_scope"]["store_id"],
                            query_id=query.query_id,
                            retrieval_execution_id=canonical_sha256(
                                {
                                    "schema_version": 1,
                                    "query_id": query.query_id,
                                    "top_n": top_k,
                                }
                            ),
                            question=query.question,
                            top_n=top_k,
                            question_time_ms=None,
                        )
                    )
                    items = list(search_result.items)
                    item_provenance = [
                        item.provenance_status.value for item in items
                    ]
                    provenance_status = (
                        "supported"
                        if not item_provenance
                        or all(
                            value == "supported"
                            for value in item_provenance
                        )
                        else (
                            "partial"
                            if any(
                                value == "supported"
                                for value in item_provenance
                            )
                            else "unavailable"
                        )
                    )
                    events_by_item = [
                        tuple(item.source_event_ids) for item in items
                    ]
                    sessions_by_item = [
                        tuple(item.source_session_ids)
                        or tuple(
                            sorted(
                                {
                                    session
                                    for event in item.source_event_ids
                                    for session in key_sessions.get(event, ())
                                }
                            )
                        )
                        for item in items
                    ]
                    public_wall_ms = search_result.retrieval_wall_ms
                    storage_wall_ms = search_result.raw_response.get("storage_recall_wall_ms")
                    native_result = search_result
                    observations = http_client.read_observations(
                        build_payload["sut_scope"]["store_id"],
                        watermark=search_result.observation_watermark,
                        after_sequence=http_observation_cursor,
                    )
                    if observations:
                        http_observation_cursor = max(
                            http_observation_cursor,
                            max(item.sequence for item in observations),
                        )
                    query_observations = tuple(
                        item
                        for item in observations
                        if item.query_id == query.query_id
                    )
                    sut_usage = _usage_from_sut_observations(
                        query_observations
                    )
                    _record_sut_query_audit(query_observations, audit_path, query_id=query.query_id, run_id=args.run_id)
                else:
                    assert harness is not None
                    with model_call_boundary(call_context):
                        outcome = harness.sut.search(
                            query.question,
                            Context(scope=scope, extensions=extensions),
                            filters=question_message_filter(str(query_payload["source_id"]), query.question_time),
                            as_of=None,
                            top_k=top_k,
                            disclosure=(
                                DisclosureLevel.L2
                                if schema_enabled
                                else DisclosureLevel.L0
                            ),
                            query_id=query.query_id,
                            sample_id=scope.user,
                        )
                    items = list(outcome.result.items)
                    provenance_status = "supported"
                    events_by_item = [
                        tuple(
                            sorted(
                                {
                                    event
                                    for uid in ids
                                    for event in inverse.get(uid, ())
                                }
                            )
                        )
                        for ids in ranked_provenance_units(outcome.result)
                    ]
                    sessions_by_item = [
                        tuple(
                            sorted(
                                {
                                    session
                                    for event in events
                                    for session in key_sessions.get(event, ())
                                }
                            )
                        )
                        for events in events_by_item
                    ]
                    public_wall_ms = outcome.public_wall_ms
                    storage_wall_ms = outcome.storage_recall_wall_ms
                    native_result = outcome.result
                    query_observations = ()
                    sut_usage = {}
                contents = [str(item.content) for item in items[:top_k]]
                context_metrics = count_context_tokens(contents, ())
                search_usage = _collect_query_usage(
                    audit_path,
                    query.query_id,
                    start_offset=query_audit_offset,
                )
                ranked_events = tuple(
                    dict.fromkeys(
                        event for row in events_by_item[:top_k] for event in row
                    )
                )
                ranked_ids = [
                    str(
                        getattr(item, "unit_id", None)
                        or getattr(item, "native_id", "")
                    )
                    for item in items
                ]
                retrieval_snapshot = {
                    "schema_version": 1,
                    "query_id": query.query_id,
                    "history_id": history.history_id,
                    "status": "succeeded",
                    "provenance_status": provenance_status,
                    "requested_top_n": top_k,
                    "returned_count": len(items),
                    "public_wall_ms": public_wall_ms,
                    "storage_recall_wall_ms": storage_wall_ms,
                    "ranked_unit_ids": ranked_ids,
                    "ranked_items": snapshot_value(items),
                    "contents": contents,
                    "events_by_item": [list(row) for row in events_by_item],
                    "context_session_ids": [list(row) for row in sessions_by_item],
                    "native_result": snapshot_value(native_result),
                    "sut_observations": snapshot_value(query_observations),
                    "sut_usage": sut_usage,
                    "returned_text_tokens": context_metrics["returned_text_tokens"],
                    "item_count": context_metrics["item_count"],
                    "cost": search_usage,
                }
                snapshot_relpath = retrieval_snapshot_path(query.query_id, top_k)
                snapshot_path = Path(args.artifact_root) / snapshot_relpath
                _write_json(snapshot_path, retrieval_snapshot)
                retrieval_record = {
                    "status": "succeeded",
                    "provenance_status": provenance_status,
                    "artifact_path": snapshot_relpath,
                    "artifact_sha256": _sha256_file(snapshot_path),
                    "requested_top_n": top_k,
                    "returned_count": len(items),
                    "public_wall_ms": public_wall_ms,
                    "storage_recall_wall_ms": storage_wall_ms,
                    "ranked_unit_ids": ranked_ids,
                    "ranked_items": snapshot_value(items),
                    "contents": contents,
                    "events_by_item": [list(row) for row in events_by_item],
                    "context_session_ids": [
                        list(row) for row in sessions_by_item
                    ],
                    "returned_text_tokens": context_metrics[
                        "returned_text_tokens"
                    ],
                    "sut_observations": snapshot_value(query_observations),
                    "sut_usage": sut_usage,
                    "cost": search_usage,
                }
                retrieval_evaluation = _query_evaluation(
                    query=query,
                    query_payload=query_payload,
                    history=history,
                    top_k=top_k,
                    retrieval_status="succeeded",
                    qa_status="unavailable",
                    protocol_id=binding.resolved_protocol,
                    provenance_status=provenance_status,
                    ranked_events=ranked_events,
                    events_by_item=tuple(events_by_item[:top_k]),
                    sessions_by_item=tuple(sessions_by_item[:top_k]),
                    usage=search_usage,
                    metrics={
                        "memory_retrieval_e2e_wall_ms": float(public_wall_ms),
                        "retrieved_context_count": float(len(contents)),
                        "returned_text_tokens": float(
                            context_metrics["returned_text_tokens"]
                        ),
                    },
                )
                rows[str(top_k)] = {
                    "retrieval": retrieval_record,
                    "cost": search_usage,
                    "evaluation": snapshot_value(retrieval_evaluation),
                }
                _write_query_state(
                    args,
                    query=query,
                    history=history,
                    extensions=extensions,
                    rows=rows,
                )

                def observe_answer_input(answer_input) -> None:
                    context_metrics.update(
                        count_context_tokens(
                            answer_input.contexts,
                            answer_input.rendered_context_fragments,
                        )
                    )

                execution = runner.execute(
                    protocol_query,
                    contents,
                    context_session_ids=sessions_by_item[:top_k],
                    observe_answer_input=observe_answer_input,
                )
                usage = _collect_query_usage(
                    audit_path,
                    query.query_id,
                    start_offset=query_audit_offset,
                )
                evaluation = _query_evaluation(
                    query=query,
                    query_payload=query_payload,
                    history=history,
                    top_k=top_k,
                    retrieval_status="succeeded",
                    qa_status="succeeded",
                    protocol_id=execution.protocol_id,
                    provenance_status=provenance_status,
                    ranked_events=ranked_events,
                    events_by_item=tuple(events_by_item[:top_k]),
                    sessions_by_item=tuple(sessions_by_item[:top_k]),
                    execution=execution,
                    usage=usage,
                    metrics={
                        "memory_retrieval_e2e_wall_ms": float(public_wall_ms),
                        **(
                            {"storage_recall_wall_ms": float(storage_wall_ms)}
                            if storage_wall_ms is not None
                            else {}
                        ),
                        "answer_latency_ms": execution.answer_latency_ms,
                        "judge_latency_ms": execution.judge_latency_ms,
                        **(
                            {
                                "answer_upstream_latency_ms": float(
                                    usage["by_stage"]["answer"][
                                        "upstream_latency_ms_sum"
                                    ]
                                )
                            }
                            if usage.get("by_stage", {})
                            .get("answer", {})
                            .get("upstream_latency_count", 0)
                            > 0
                            else {}
                        ),
                        **(
                            {
                                "judge_upstream_latency_ms": float(
                                    usage["by_stage"]["judge"][
                                        "upstream_latency_ms_sum"
                                    ]
                                )
                            }
                            if usage.get("by_stage", {})
                            .get("judge", {})
                            .get("upstream_latency_count", 0)
                            > 0
                            else {}
                        ),
                        "retrieved_context_count": float(len(contents)),
                        **_sut_usage_metrics(sut_usage),
                        **{
                            key: float(value)
                            for key, value in context_metrics.items()
                        },
                        **{
                            f"judge_{key}": float(value)
                            for key, value in execution.judge.metadata.items()
                            if isinstance(value, (int, float))
                            and not isinstance(value, bool)
                        },
                    },
                )
                wall_latency_ms = (
                    public_wall_ms
                    + execution.answer_latency_ms
                    + execution.judge_latency_ms
                )
                has_cache_hit = (
                    int(usage.get("cache", {}).get("hit", 0)) > 0
                    or bool(getattr(execution, "has_cache_hit", False))
                )
                upstream_latency_ms = (
                    wall_latency_ms
                    if (evaluation.cache_status != "hit" and not has_cache_hit)
                    else None
                )
                evaluation = replace(
                    evaluation,
                    latency_ms=wall_latency_ms,
                    upstream_latency_ms=upstream_latency_ms,
                )
                rows[str(top_k)].update(
                    {
                        "protocol_binding": snapshot_value(execution.binding),
                        "answer": snapshot_value(execution.answer),
                        "answer_raw": execution.answer_raw,
                        "judge": snapshot_value(execution.judge),
                        "judge_outputs": list(execution.judge_outputs),
                        "cost": {
                            **usage,
                            "answer_latency_ms": execution.answer_latency_ms,
                            "judge_latency_ms": execution.judge_latency_ms,
                        },
                        "evaluation": snapshot_value(evaluation),
                    }
                )
                _write_query_state(
                    args,
                    query=query,
                    history=history,
                    extensions=extensions,
                    rows=rows,
                )
            except Exception as exc:
                if http_client is not None:
                    failed_store_id = build_payload["sut_scope"]["store_id"]
                    try:
                        failed_status = http_client.status(failed_store_id)
                        failed_observations = http_client.read_observations(failed_store_id, watermark=failed_status.observation_watermark)
                        _record_sut_query_audit(failed_observations, audit_path, query_id=query.query_id, run_id=args.run_id)
                    except Exception as observation_error:
                        _write_json(Path(args.output_dir) / "sut-observation-error.json", {
                            "status": "unavailable", "error_type": type(observation_error).__name__,
                            "query_id": query.query_id,
                        })
                usage = _collect_query_usage(
                    Path(args.output_dir) / "api_audit.jsonl",
                    query.query_id,
                    start_offset=query_audit_offset,
                )
                retrieval_record = rows.get(str(top_k), {}).get("retrieval")
                retrieval_status = (
                    "succeeded"
                    if isinstance(retrieval_record, Mapping)
                    and retrieval_record.get("status") == "succeeded"
                    else "failed"
                )
                qa_status = (
                    "failed" if retrieval_status == "succeeded" else "unavailable"
                )
                provenance_status = (
                    str(retrieval_record.get("provenance_status", "unavailable"))
                    if isinstance(retrieval_record, Mapping)
                    else "unavailable"
                )
                events = (
                    tuple(
                        tuple(str(value) for value in row)
                        for row in retrieval_record.get("events_by_item", ())
                    )
                    if isinstance(retrieval_record, Mapping)
                    else ()
                )
                sessions = (
                    tuple(
                        tuple(str(value) for value in row)
                        for row in retrieval_record.get(
                            "context_session_ids", ()
                        )
                    )
                    if isinstance(retrieval_record, Mapping)
                    else ()
                )
                ranked_events = tuple(
                    dict.fromkeys(event for row in events for event in row)
                )
                evaluation = _query_evaluation(
                    query=query,
                    query_payload=query_payload,
                    history=history,
                    top_k=top_k,
                    retrieval_status=retrieval_status,
                    qa_status=qa_status,
                    protocol_id=binding.resolved_protocol,
                    provenance_status=provenance_status,
                    ranked_events=ranked_events,
                    events_by_item=events,
                    sessions_by_item=sessions,
                    usage=usage,
                    metrics={
                        "failure": 1.0,
                        **(
                            {
                                "memory_retrieval_e2e_wall_ms": float(
                                    retrieval_record["public_wall_ms"]
                                ),
                                "returned_text_tokens": float(
                                    retrieval_record["returned_text_tokens"]
                                ),
                                **_sut_usage_metrics(
                                    retrieval_record.get("sut_usage", {})
                                ),
                            }
                            if isinstance(retrieval_record, Mapping)
                            else {}
                        ),
                    },
                )
                rows[str(top_k)] = {
                    **rows.get(str(top_k), {}),
                    "status": "failed",
                    "error": {
                        "type": type(exc).__name__,
                        "message": str(exc)[:4000],
                    },
                    "retrieval": retrieval_record
                    or {
                        "status": "failed",
                        "requested_top_n": top_k,
                        "error_type": type(exc).__name__,
                    },
                    "cost": usage,
                    "evaluation": snapshot_value(evaluation),
                }
                _write_query_state(
                    args,
                    query=query,
                    history=history,
                    extensions=extensions,
                    rows=rows,
                )
                errors.append(f"top{top_k}: {type(exc).__name__}: {exc}")
    finally:
        if http_client is not None:
            http_client.close()
    if errors:
        raise RuntimeError("; ".join(errors))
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
    parser.add_argument("--sut-config")
    parser.add_argument("--evaluator-config")
    parser.add_argument("--reuse-result-root")
    parser.add_argument("--reuse-run-id")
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
        sut_config, _evaluator_config = _load_comparison_configs(args)
        if sut_config is not None and sut_config.spec.kind != "jiuwen":
            history = history_from_mapping(payload["history"])
            client = build_memory_sut(sut_config)
            scope = _http_sut_scope(
                run_id=args.run_id,
                history_id=history.history_id,
                method_fingerprint=args.method_fingerprint,
                deployment_id=os.getenv("DEPLOYMENT_ID", args.run_id),
                attempt=int(args.attempt),
            )
            client.delete(scope.store_id)
            client.close()
            return {
                "attempted": True,
                "results": [{
                    "store_id": scope.store_id,
                    "ok": True,
                    "backend": sut_config.spec.kind,
                }],
            }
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
