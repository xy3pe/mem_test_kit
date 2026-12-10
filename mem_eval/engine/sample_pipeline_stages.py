"""Stage payload helpers, result serialization, and store sealing for SamplePipeline."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.dataset_types import (
    CaseOutcome,
    Dataset,
    DatasetQueryCase,
    MemorySeed,
    MetricResult,
    RunResult,
)
from mem_eval.common.contracts.events import Event, EventActor, EventContext
from mem_eval.common.contracts.memory_store import MemoryStoreAllocation
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.lifecycle import (
    MemoryStoreLifecycle,
    SealStoreRequest,
    StoreBackendClients,
    persisted_unit_content,
)
from mem_eval.engine.stage_graph import StageGraph
from mem_eval.metrics.ir_metrics import ir_metrics
from mem_eval.metrics.perf_metrics import perf_metrics
from mem_eval.metrics.qa_metrics import qa_accuracy
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.backend_clients import MemoryStoreBackends
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.harness import ADAPTER_CONTRACT_VERSION, PRIVATE_BOUNDARIES
from mem_eval.sut.observer import snapshot_value

BackendFactory = Callable[[Any], AbstractContextManager[MemoryStoreBackends]]


@dataclass(frozen=True)
class SamplePipelineConfig:
    """Configuration bundle for executing one formal resumable sample pipeline."""

    dataset: Dataset
    sample_id: int
    sample_attempt: int
    run_id: str
    run_attempt_id: str
    method_fingerprint: str
    deployment_id: str
    run_store: RunStore
    artifact_store: ArtifactStore
    judge: Any
    owner_id: str
    artifact_dir: str | None = None
    config: Any = None
    config_factory: Callable[[], Any] | None = None
    manifest_path: str | Path | None = None
    ir_ks: tuple[int, ...] = (10, 40, 50)
    report_metadata: Mapping[str, Any] | None = None
    memory_store_reuse_result: str | None = None
    memory_store_reuse_run_id: str | None = None
    backend_factory: BackendFactory | None = None


@dataclass(frozen=True)
class SamplePipelineResult:
    """Final materialized result of executing a single formal sample pipeline."""

    run_result: RunResult
    qa_records: tuple[Mapping[str, Any], ...]
    stage_ids: Mapping[str, str]
    memory_store_manifest_path: str
    result_payload: Mapping[str, Any]


@dataclass(frozen=True)
class FinalizeStageInput:
    """Inputs for assembling the final ``sample.finalize`` stage payload."""

    dataset_name: str
    ir_ks: tuple[int, ...]
    report_metadata: Mapping[str, Any]
    stage_ids: Mapping[str, str]
    outcome: CaseOutcome
    scores: Mapping[int, float]
    records: Mapping[int, Mapping[str, Any]]
    query_id: str


@dataclass(frozen=True)
class SealAttemptContext:
    """Run/sample identity and dependencies needed to seal a sample memory store."""

    run_id: str
    sample_id: int
    sample_attempt: int
    run_store: RunStore
    lifecycle: MemoryStoreLifecycle
    backend_factory: BackendFactory
    manifest_path: str | Path | None = None


class StageJudge:
    """Adapter serving precomputed per-cutoff judge scores to ``qa_accuracy``."""

    def __init__(self, scores: Mapping[int, float]) -> None:
        self._scores = dict(scores)

    def score_cutoffs(
        self,
        _query: Any,
        _expected: Any,
        _contexts: Any,
        _meta: Any = None,
    ) -> dict[int, float]:
        """Return precomputed cutoff scores without invoking external judges."""
        return dict(self._scores)


def sample_task_payload_sha256(
    sample_id: int,
    query: DatasetQueryCase,
    seeds: Sequence[MemorySeed],
) -> str:
    """Compute canonical SHA-256 identity of a sample's seeds and query input."""
    return canonical_sha256(
        {
            "schema_version": 1,
            "sample_id": sample_id,
            "seeds": snapshot_value(seeds),
            "query": snapshot_value(query),
        }
    )


def register_sample_run_and_task(
    cfg: SamplePipelineConfig,
    case: DatasetQueryCase,
    seeds: Sequence[MemorySeed],
) -> str:
    """Register the run and sample task in ``RunStore`` and return the deterministic task ID."""
    cfg.run_store.register_run(
        cfg.run_id,
        cfg.method_fingerprint,
        cfg.deployment_id,
        cfg.run_attempt_id,
        status="running",
    )
    task_id = canonical_sha256(
        {
            "schema_version": 1,
            "run_id": cfg.run_id,
            "sample_id": cfg.sample_id,
            "sample_attempt": cfg.sample_attempt,
            "kind": "longmemeval.sample",
        }
    )
    cfg.run_store.register_task(
        task_id,
        cfg.run_id,
        cfg.sample_id,
        cfg.sample_attempt,
        kind="longmemeval.sample",
        payload_sha256=sample_task_payload_sha256(cfg.sample_id, case, seeds),
        status="running",
    )
    return task_id


def run_result_to_json(run: RunResult) -> dict[str, Any]:
    """Serialize ``RunResult`` into the canonical machine-readable report dictionary."""
    return {
        "dataset": run.dataset,
        "n_queries": run.n_queries,
        "config": run.config_summary,
        "metrics": {
            metric.name: {"value": metric.value, "detail": metric.detail} for metric in run.metrics
        },
        "cases": [
            {
                "query_id": case.query_id,
                "ranked": case.ranked_unit_ids,
                "relevant": sorted(case.relevant_unit_ids),
                "relevant_key_units": case.relevant_key_unit_ids,
                "n_returned": len(case.ranked_unit_ids),
                "context_session_ids": case.context_session_ids,
                "memory_retrieval_e2e_wall_ms": case.memory_retrieval_e2e_wall_ms,
                "storage_recall_wall_ms": case.storage_recall_wall_ms,
            }
            for case in run.per_case
        ],
    }


def case_outcome_from_payload(payload: Mapping[str, Any]) -> CaseOutcome:
    """Reconstruct a ``CaseOutcome`` from a ``sample.retrieve`` stage checkpoint payload."""
    return CaseOutcome(
        query_id=str(payload["query_id"]),
        query_text=str(payload["query_text"]),
        ranked_unit_ids=[str(item) for item in payload["ranked_unit_ids"]],
        relevant_unit_ids={str(item) for item in payload["relevant_unit_ids"]},
        contents=[str(item) for item in payload["contents"]],
        context_dates=[str(item) for item in payload["context_dates"]],
        trajectory=list(payload.get("trajectory", [])),
        context_message_dates=[str(item) for item in payload.get("context_message_dates", [])],
        context_event_dates=[str(item) for item in payload.get("context_event_dates", [])],
        context_session_ids=[[str(sid) for sid in sids] for sids in payload["context_session_ids"]],
        memory_retrieval_e2e_wall_ms=float(payload.get("memory_retrieval_e2e_wall_ms", 0.0)),
        storage_recall_wall_ms=float(payload.get("storage_recall_wall_ms", 0.0)),
        expected_answer=str(payload.get("expected_answer", "")),
        metadata={str(key): str(value) for key, value in payload.get("metadata", {}).items()},
        relevant_key_unit_ids={
            str(key): [str(item) for item in values]
            for key, values in payload.get("relevant_key_unit_ids", {}).items()
        },
    )


def run_result_from_payload(payload: Mapping[str, Any]) -> RunResult:
    """Reconstruct a ``RunResult`` from a serialized ``sample.finalize`` payload."""
    metrics = [
        MetricResult(
            name=str(name),
            value=float(item["value"]),
            detail={str(key): float(value) for key, value in item.get("detail", {}).items()},
        )
        for name, item in payload.get("metrics", {}).items()
    ]
    cases = [
        CaseOutcome(
            query_id=str(item["query_id"]),
            query_text="",
            ranked_unit_ids=[str(value) for value in item.get("ranked", [])],
            relevant_unit_ids={str(value) for value in item.get("relevant", [])},
            contents=[],
            context_dates=[],
            trajectory=[],
            context_session_ids=[
                [str(sid) for sid in sids] for sids in item.get("context_session_ids", [])
            ],
            memory_retrieval_e2e_wall_ms=float(item.get("memory_retrieval_e2e_wall_ms", 0.0)),
            storage_recall_wall_ms=float(item.get("storage_recall_wall_ms", 0.0)),
            relevant_key_unit_ids={
                str(key): [str(value) for value in values]
                for key, values in item.get("relevant_key_units", {}).items()
            },
        )
        for item in payload.get("cases", [])
    ]
    return RunResult(
        dataset=str(payload["dataset"]),
        n_queries=int(payload["n_queries"]),
        metrics=metrics,
        per_case=cases,
        config_summary={str(key): str(value) for key, value in payload.get("config", {}).items()},
    )


def sut_provenance(harness: EvalHarness | None = None) -> dict[str, Any]:
    """Read SUT commit, adapter contract version, and private observation boundaries."""
    actual: dict[str, Any] = {}
    if harness is not None:
        provider = getattr(getattr(harness, "sut", None), "provenance", None)
        if callable(provider):
            actual = dict(provider())
    return {
        **actual,
        "sut_commit": actual.get("sut_commit") or os.getenv("SUT_COMMIT", ""),
        "adapter_contract_version": actual.get(
            "adapter_contract_version", ADAPTER_CONTRACT_VERSION
        ),
        "private_boundaries": list(actual.get("private_boundaries", PRIVATE_BOUNDARIES)),
    }


def build_finalize_payload(finalize_input: FinalizeStageInput) -> dict[str, Any]:
    """Compute IR, performance, and QA metrics and assemble ``sample.finalize`` output."""
    cutoff_scores = {int(key): float(value) for key, value in finalize_input.scores.items()}
    staged_judge = StageJudge(cutoff_scores)
    metrics: list[MetricResult] = []
    for factory in (
        ir_metrics(ks=finalize_input.ir_ks),
        perf_metrics(),
        qa_accuracy(judge=staged_judge),
    ):
        metrics.extend(factory([finalize_input.outcome]))
    run_result = RunResult(
        dataset=finalize_input.dataset_name,
        n_queries=1,
        metrics=metrics,
        per_case=[finalize_input.outcome],
        config_summary={},
    )
    cutoff_records = {
        str(cutoff): dict(record) for cutoff, record in sorted(finalize_input.records.items())
    }
    primary_cutoff = str(int(finalize_input.outcome.metadata["answer_cutoff"]))
    if primary_cutoff not in cutoff_records:
        raise ValueError(f"primary answer cutoff {primary_cutoff} has no QA record")
    qa_record = dict(cutoff_records[primary_cutoff])
    qa_record["cutoffs"] = cutoff_records
    payload = run_result_to_json(run_result)
    payload["qa_records"] = [qa_record]
    payload["query_id"] = finalize_input.query_id
    payload["evaluation_protocol"] = {
        **finalize_input.report_metadata,
        "run_store_mode": "stage",
        "stage_ids": dict(finalize_input.stage_ids),
    }
    return payload


def stage_nodes_by_prefix(graph: StageGraph, prefix: str) -> list[Any]:
    """Return topologically ordered stage nodes whose names start with ``prefix``."""
    return [node for node in graph.ordered_nodes() if node.name.startswith(prefix)]


def seal_memory_store(
    ctx: SealAttemptContext,
    allocation: MemoryStoreAllocation,
    ingest_payload: Mapping[str, Any],
    query_id: str,
) -> None:
    """Idempotently seal a newly allocated sample memory store and publish its manifest."""
    existing = ctx.run_store.list_events(ctx.run_id, "memory_store.sealed")
    already_sealed = any(
        event.payload.get("memory_store_id") == allocation.memory_store_id for event in existing
    )
    if already_sealed:
        return
    persisted = list(ingest_payload.get("persisted_units", []))
    provenance = dict(ingest_payload.get("provenance", {}))
    with ctx.backend_factory(allocation) as backends:
        request = SealStoreRequest(
            sut_commit=str(provenance.get("sut_commit", "")),
            adapter_contract_version=str(provenance.get("adapter_contract_version", "")),
            unit_ids=[str(item.get("id", "")) for item in persisted],
            unit_contents=[persisted_unit_content(item) for item in persisted],
            index_manifest={
                "elasticsearch": list(allocation.elasticsearch.indexes),
                "milvus": list(allocation.milvus.collections),
                "query_id": query_id,
            },
            publish_path=ctx.manifest_path or None,
            clients=StoreBackendClients(
                redis_client=backends.redis_client,
                elasticsearch_client=backends.elasticsearch_client,
                milvus_client=backends.milvus_client,
            ),
        )
        ctx.lifecycle.seal(allocation, request)


def seal_failed_attempt(
    ctx: SealAttemptContext,
    allocation: MemoryStoreAllocation,
    harness: EvalHarness,
    scope: Any,
    failure: tuple[str, BaseException],
) -> None:
    """Best-effort seal of an allocated store after attempt failure; audits seal errors."""
    query_id, error = failure
    try:
        persisted = list(harness.persisted_units(scope))
        seal_memory_store(
            ctx,
            allocation,
            {
                "persisted_units": snapshot_value(persisted),
                "provenance": sut_provenance(harness),
            },
            query_id,
        )
    except Exception as seal_error:
        ctx.run_store.append_event(
            Event(
                schema_version=1,
                event_id=str(uuid.uuid4()),
                event_type="memory_store.seal_failed",
                actor=EventActor.CONTROL,
                occurred_at=datetime.now(UTC).isoformat(timespec="microseconds"),
                context=EventContext(
                    run_id=ctx.run_id,
                    sample_id=ctx.sample_id,
                    sample_attempt=ctx.sample_attempt,
                ),
                payload={
                    "memory_store_id": allocation.memory_store_id,
                    "attempt_error_type": error.__class__.__name__,
                    "seal_error_type": seal_error.__class__.__name__,
                    "seal_error": str(seal_error)[:1000],
                },
            )
        )


__all__ = [
    "BackendFactory",
    "FinalizeStageInput",
    "SamplePipelineConfig",
    "SamplePipelineResult",
    "SealAttemptContext",
    "StageJudge",
    "build_finalize_payload",
    "case_outcome_from_payload",
    "register_sample_run_and_task",
    "run_result_from_payload",
    "run_result_to_json",
    "sample_task_payload_sha256",
    "seal_failed_attempt",
    "seal_memory_store",
    "stage_nodes_by_prefix",
    "sut_provenance",
]
