"""Execute canonical history-build jobs for local Jiuwen and HTTP native SUTs."""

from __future__ import annotations

import argparse
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any

from mem_eval.common.contracts.dataset_types import MemorySeed
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.contracts.sut import AddRequest, BuildState, SUTScope
from mem_eval.engine.launcher.manifest import (
    history_build_path,
    history_from_mapping,
    history_query_index_path,
)
from mem_eval.engine.lifecycle import (
    AllocationEnvironmentSpec,
    MemoryStoreLifecycle,
    SealStoreRequest,
    StoreBackendClients,
    allocation_from_environment,
    apply_allocation_to_environment,
    persisted_unit_content,
)
from mem_eval.engine.sut_config import SUTRuntimeConfig
from mem_eval.engine.workers.canonical_io import (
    build_query_index_payload,
    canonical_manifest_sha256,
    http_sut_scope,
    read_json,
    refresh_elasticsearch_indexes,
    should_flush_running_metrics,
    usage_from_sut_observations,
    write_json,
)
from mem_eval.metrics.add_usage import collect_add_usage, sum_add_usage
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.backend_clients import open_memory_store_backends
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.factory import build_memory_sut
from mem_eval.sut.observer import snapshot_value

DATELESS_OBSERVATION_DATE = "2024-01-01"
_EXTRA_DATE_FORMATS = ("%B-%d-%Y", "%b-%d-%Y", "%Y/%m/%d", "%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S")
_IGNORED_EVENT_METADATA_KEYS = frozenset({"infer", "middle", "middle_interval", "procedural"})


@dataclass(frozen=True)
class HistoryJobContext:
    """Validated inputs shared across Jiuwen, HTTP, and reuse history builds."""

    class_payload: Mapping[str, Any]
    history: Any
    scope: Any
    sample_id: int
    output_dir: Path


def parse_datetime(value: object) -> datetime | None:
    """Parse an ISO-8601 or legacy benchmark timestamp string into a UTC-aware datetime."""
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
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def seeds_from_history(
    history_payload: Mapping[str, Any], scope: Any, *, infer: bool
) -> list[MemorySeed]:
    """Convert a serialized canonical history artifact into ordered ``MemorySeed`` items."""
    if not isinstance(infer, bool):
        raise ValueError("history add infer must be a boolean")
    history = history_from_mapping(history_payload["history"])
    answer_sessions = tuple(
        sorted(
            {
                sid
                for query_item in history_payload.get("queries", ())
                for sid in query_item.get("answer_session_ids", ())
            }
        )
    )
    question_type = str(history.metadata.get("question_type", ""))
    seeds: list[MemorySeed] = []
    for event in history.events:
        metadata: dict[str, Any] = {
            str(k): str(v)
            for k, v in event.metadata.items()
            if k not in _IGNORED_EVENT_METADATA_KEYS
        }
        occurred_at = parse_datetime(event.timestamp)
        metadata.update(
            session_id=event.session_id, turn_id=event.turn_id, role=event.role, infer=infer
        )
        if not str(metadata.get("observation_date") or "").strip():
            obs_date = occurred_at.date().isoformat() if occurred_at else DATELESS_OBSERVATION_DATE
            metadata["observation_date"] = obs_date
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
                question_type=question_type,
            )
        )
    return seeds


def write_add_metrics(
    ctx: HistoryJobContext,
    status: str,
    wall_ms: float | None,
    turns: list[dict[str, Any]],
    **extra: Any,
) -> None:
    """Write ``add_metrics.json`` with fast non-fsync mode while running."""
    running = status == "running"
    payload: dict[str, Any] = {
        "history_id": ctx.history.history_id,
        "source_id": ctx.class_payload["source_id"],
        "status": status,
        "wall_ms": wall_ms,
        "turns": turns,
        "usage": {},
        **extra,
    }
    write_json(
        ctx.output_dir / "add_metrics.json",
        payload,
        fsync=not running,
        indent=None if running else 2,
    )


def _make_http_scope(args: argparse.Namespace, history_id: str) -> SUTScope:
    return http_sut_scope(
        run_id=args.run_id,
        history_id=history_id,
        method_fingerprint=args.method_fingerprint,
        deployment_id=os.getenv("DEPLOYMENT_ID", args.run_id),
        attempt=int(args.attempt),
    )


def _wait_for_sut_completion(client: Any, store_id: str, *, timeout_seconds: float) -> Any:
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


def _ingest_http_events(
    client: Any, sut_scope: SUTScope, ctx: HistoryJobContext, history_started: float
) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    last_flush = history_started
    write_add_metrics(ctx, "running", 0.0, [])
    client.create(sut_scope)
    history_sha = canonical_sha256(ctx.history)
    for event in ctx.history.events:
        request_id = canonical_sha256(
            {"schema_version": 1, "store_id": sut_scope.store_id, "event_id": event.event_id}
        )
        started = perf_counter()
        receipt = client.add(
            AddRequest(
                scope=sut_scope,
                request_id=request_id,
                event=event,
                history_payload_sha256=history_sha,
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
        if not receipt.accepted or should_flush_running_metrics(len(turns), last_flush, now):
            write_add_metrics(ctx, "running", (now - history_started) * 1000.0, turns)
            last_flush = now
        if not receipt.accepted:
            raise RuntimeError(f"memory SUT rejected event {event.event_id}: {receipt.state}")
    return turns


def run_http_history_job(
    args: argparse.Namespace, ctx: HistoryJobContext, sut_config: SUTRuntimeConfig
) -> int:
    """Build and seal one canonical history against an HTTP mem-eval-sut-v1 service."""
    client = build_memory_sut(sut_config)
    sut_scope = _make_http_scope(args, ctx.history.history_id)
    history_started = perf_counter()
    turns = _ingest_http_events(client, sut_scope, ctx, history_started)
    client.seal(sut_scope.store_id)
    timeout = float(
        os.getenv(
            "MEMORY_SUT_BUILD_TIMEOUT_SECONDS",
            os.getenv("CANONICAL_SUT_BUILD_TIMEOUT_SECONDS", "43200"),
        )
    )
    status = _wait_for_sut_completion(client, sut_scope.store_id, timeout_seconds=timeout)
    if not status.observation_complete or status.completed_operations != len(ctx.history.events):
        raise RuntimeError("memory SUT completion evidence is incomplete")

    observations = client.read_observations(
        sut_scope.store_id, watermark=status.observation_watermark
    )
    turn_op_ids = {turn["operation_id"] for turn in turns}
    for turn in turns:
        op_obs = tuple(item for item in observations if item.operation_id == turn["operation_id"])
        turn["usage"] = usage_from_sut_observations(op_obs)
        turn["completed_wall_ms"] = sum(
            item.duration_ms or 0 for item in op_obs if item.work_kind == "native_operation"
        )
    deferred = tuple(item for item in observations if item.operation_id not in turn_op_ids)
    observed_usage = usage_from_sut_observations(observations)
    write_add_metrics(
        ctx,
        status.build_state.value,
        (perf_counter() - history_started) * 1000.0,
        turns,
        usage=observed_usage,
        store_status=snapshot_value(status),
        observations=snapshot_value(observations),
        deferred_build_usage=usage_from_sut_observations(deferred),
        deferred_build_wall_ms=sum(
            item.duration_ms or 0 for item in deferred if item.work_kind == "native_operation"
        ),
    )
    if status.build_state is BuildState.FAILED:
        raise RuntimeError("memory SUT build failed")

    key_sessions = {
        ev.event_id: ([ev.session_id] if ev.session_id else []) for ev in ctx.history.events
    }
    write_json(
        Path(args.artifact_root) / history_build_path(ctx.history.history_id),
        {
            "schema_version": 2,
            "history_id": ctx.history.history_id,
            "source_id": ctx.class_payload["source_id"],
            "sample_id": ctx.sample_id,
            "runtime_scope": snapshot_value(ctx.scope),
            "sut_scope": snapshot_value(sut_scope),
            "sut_spec": snapshot_value(sut_config.spec),
            "key2ids": {},
            "key_sessions": key_sessions,
            "persisted_units": [],
            "native_receipts": turns,
            "store_status": snapshot_value(status),
            "observations": snapshot_value(observations),
            "usage": observed_usage,
            "seeded_event_count": len(ctx.history.events),
            "query_ids": [str(item["query_id"]) for item in ctx.class_payload.get("queries", ())],
        },
    )
    client.close()
    return 0


def record_http_history_failure(
    args: argparse.Namespace,
    ctx: HistoryJobContext,
    sut_config: SUTRuntimeConfig,
    history_started: float,
) -> None:
    """Persist partial observations and failed status when an HTTP history build aborts."""
    metrics_path = ctx.output_dir / "add_metrics.json"
    if not metrics_path.is_file():
        return
    metrics = dict(read_json(metrics_path))
    try:
        client = build_memory_sut(sut_config)
        sut_scope = _make_http_scope(args, ctx.history.history_id)
        status = client.status(sut_scope.store_id)
        obs = client.read_observations(sut_scope.store_id, watermark=status.observation_watermark)
        client.close()
        metrics["usage"] = usage_from_sut_observations(obs)
        metrics["observations"] = snapshot_value(obs)
    except Exception:
        pass
    metrics["status"] = "failed"
    metrics["wall_ms"] = (perf_counter() - history_started) * 1000.0
    write_json(metrics_path, metrics)


def _ingest_jiuwen_seeds(
    harness: EvalHarness, seeds: list[MemorySeed], ctx: HistoryJobContext
) -> tuple[list[dict[str, Any]], dict[str, float], float]:
    started = perf_counter()
    last_flush = started
    turns: list[dict[str, Any]] = []

    def record_turn(seed: MemorySeed, wall_ms: float) -> None:
        nonlocal last_flush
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
        if should_flush_running_metrics(len(turns), last_flush, now):
            write_add_metrics(ctx, "running", (now - started) * 1000.0, turns)
            last_flush = now

    try:
        add_wall_ms = harness.ingest(seeds, on_turn=record_turn)
    except Exception:
        usage = collect_add_usage(ctx.output_dir / "api_audit.jsonl", {seed.key for seed in seeds})
        for turn in turns:
            turn["usage"] = usage.get(turn["event_id"], {})
        write_add_metrics(
            ctx, "failed", (perf_counter() - started) * 1000.0, turns, usage=sum_add_usage(turns)
        )
        raise
    return turns, add_wall_ms, (perf_counter() - started) * 1000.0


def run_jiuwen_history_job(
    args: argparse.Namespace,
    ctx: HistoryJobContext,
    config: Any,
    memory_payload: Mapping[str, Any],
) -> int:
    """Ingest, seal, and index one canonical history for local Jiuwen SUT."""
    add_infer = memory_payload["globals"]["add_infer"]
    seeds = seeds_from_history(ctx.class_payload, ctx.scope, infer=add_infer)
    lifecycle = MemoryStoreLifecycle(
        RunStore(Path(args.run_store).resolve()), ArtifactStore(Path(args.artifact_root).resolve())
    )
    allocation = allocation_from_environment(
        AllocationEnvironmentSpec(
            run_id=args.run_id,
            sample_id=ctx.sample_id,
            sample_attempt=int(args.attempt),
            scope=ctx.scope,
            method_fingerprint=args.method_fingerprint,
            purpose="canonical_history_build",
        )
    )
    lifecycle.ensure_allocation(allocation)
    apply_allocation_to_environment(allocation)

    harness = EvalHarness(config=config, artifact_dir=ctx.output_dir)
    turns, add_wall_ms, history_wall_ms = _ingest_jiuwen_seeds(harness, seeds, ctx)
    usage = collect_add_usage(ctx.output_dir / "api_audit.jsonl", set(add_wall_ms))
    for turn in turns:
        turn["usage"] = usage.get(turn["event_id"], {})
    write_add_metrics(ctx, "completed", history_wall_ms, turns, usage=sum_add_usage(turns))

    persisted = harness.persisted_units(ctx.scope)
    observer = getattr(harness, "_observer", None)
    observer_snapshot = observer.snapshot() if observer else {}
    query_ids = [str(item["query_id"]) for item in ctx.class_payload.get("queries", ())]
    harness.write_scope_artifacts(ctx.scope, query_ids, persisted, observer_snapshot)
    key_sessions = {s.key: ([s.source_session_id] if s.source_session_id else []) for s in seeds}
    provenance = harness.sut.provenance()
    persisted_payloads = [snapshot_value(item) for item in persisted]
    key2ids_snapshot = snapshot_value(getattr(harness, "_key2ids", {}))

    with open_memory_store_backends(allocation) as backends:
        refresh_elasticsearch_indexes(
            backends.elasticsearch_client, allocation.elasticsearch.indexes
        )
        manifest = lifecycle.seal(
            allocation,
            SealStoreRequest(
                sut_commit=str(provenance.get("sut_commit", "")),
                adapter_contract_version=str(provenance.get("adapter_contract_version", "")),
                unit_ids=[str(getattr(item, "id", "")) for item in persisted],
                unit_contents=[persisted_unit_content(item) for item in persisted_payloads],
                index_manifest={
                    "source_id": ctx.class_payload["source_id"],
                    "history_id": ctx.history.history_id,
                    "elasticsearch": list(allocation.elasticsearch.indexes),
                    "milvus": list(allocation.milvus.collections),
                    "redis_prefix": allocation.redis.scope_prefix,
                },
                clients=StoreBackendClients(
                    redis_client=backends.redis_client,
                    elasticsearch_client=backends.elasticsearch_client,
                    milvus_client=backends.milvus_client,
                ),
            ),
        )

    artifact_root = Path(args.artifact_root)
    write_json(
        artifact_root / history_build_path(ctx.history.history_id),
        {
            "schema_version": 2,
            "history_id": ctx.history.history_id,
            "source_id": ctx.class_payload["source_id"],
            "sample_id": ctx.sample_id,
            # Keep the Inspector metadata before the first large mapping.
            "persisted_unit_count": len(persisted_payloads),
            "allocation": snapshot_value(allocation),
            "key2ids": key2ids_snapshot,
            "key_sessions": key_sessions,
            "persisted_units": persisted_payloads,
            "observer": observer_snapshot,
            "provenance": snapshot_value(provenance),
            "manifest_sha256": canonical_manifest_sha256(manifest),
            "add_infer": add_infer,
            "seeded_event_count": len(seeds),
            "query_ids": query_ids,
        },
        indent=None,
        already_snapshotted=True,
    )
    write_json(
        artifact_root / history_query_index_path(ctx.history.history_id),
        build_query_index_payload(
            ctx.history.history_id,
            key_sessions=key_sessions,
            key2ids=key2ids_snapshot,
            persisted_payloads=persisted_payloads,
        ),
        indent=None,
        already_snapshotted=True,
    )
    return 0


__all__ = [
    "DATELESS_OBSERVATION_DATE",
    "HistoryJobContext",
    "parse_datetime",
    "record_http_history_failure",
    "run_http_history_job",
    "run_jiuwen_history_job",
    "seeds_from_history",
    "write_add_metrics",
]
