"""Formal single-sample Stage pipeline for LongMemEval."""

from __future__ import annotations

import os
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from ..contracts.events import Event, EventActor, EventContext
from ..contracts.specs import canonical_sha256
from ..core.harness import EvalHarness
from ..core.types import (
    CaseOutcome,
    Dataset,
    MemorySeed,
    MetricResult,
    QueryCase,
    RunResult,
)
from ..core.report import to_json
from ..metrics.ir_metrics import ir_metrics
from ..metrics.perf_metrics import perf_metrics
from ..metrics.qa_metrics import qa_accuracy
from ..storage.artifact_store import ArtifactStore
from ..storage.run_store import RunStore
from ..sut.backend_clients import (
    MemoryStoreBackends,
    open_memory_store_backends,
)
from ..sut.observer import snapshot_value
from .memory_store_lifecycle import (
    MemoryStoreLifecycle,
    allocation_from_environment,
    apply_allocation_to_environment,
)
from .memory_store_reuse import (
    READONLY_REUSE_PURPOSE,
    ResolvedMemoryStoreReuse,
    memory_store_reuse_request,
    persisted_unit_content,
    resolve_memory_store_reuse,
    restore_source_scope,
    verify_live_memory_store,
    write_reuse_record,
)
from .stage_executor import StageExecutor
from .stage_graph import StageGraph, longmemeval_stage_graph


@dataclass(frozen=True)
class SamplePipelineResult:
    run_result: RunResult
    qa_records: tuple[Mapping[str, Any], ...]
    stage_ids: Mapping[str, str]
    memory_store_manifest_path: str
    result_payload: Mapping[str, Any]


class _StageJudge:
    def __init__(self, scores: Mapping[int, float]) -> None:
        self._scores = dict(scores)

    def score_cutoffs(self, _query, _expected, _contexts, _meta=None):
        return dict(self._scores)


def sample_task_payload_sha256(
    sample_id: int,
    query: QueryCase,
    seeds: Sequence[MemorySeed],
) -> str:
    return canonical_sha256(
        {
            "schema_version": 1,
            "sample_id": sample_id,
            "seeds": snapshot_value(seeds),
            "query": snapshot_value(query),
        }
    )


def _case_outcome(payload: Mapping[str, Any]) -> CaseOutcome:
    return CaseOutcome(
        query_id=str(payload["query_id"]),
        query_text=str(payload["query_text"]),
        ranked_unit_ids=[str(item) for item in payload["ranked_unit_ids"]],
        relevant_unit_ids={str(item) for item in payload["relevant_unit_ids"]},
        contents=[str(item) for item in payload["contents"]],
        context_dates=[str(item) for item in payload["context_dates"]],
        trajectory=list(payload.get("trajectory", [])),
        context_message_dates=[
            str(item) for item in payload.get("context_message_dates", [])
        ],
        context_event_dates=[
            str(item) for item in payload.get("context_event_dates", [])
        ],
        context_session_ids=[
            [str(session_id) for session_id in session_ids]
            for session_ids in payload["context_session_ids"]
        ],
        memory_retrieval_e2e_wall_ms=float(
            payload.get("memory_retrieval_e2e_wall_ms", 0.0)
        ),
        storage_recall_wall_ms=float(payload.get("storage_recall_wall_ms", 0.0)),
        expected_answer=str(payload.get("expected_answer", "")),
        metadata={str(key): str(value) for key, value in payload.get("metadata", {}).items()},
        relevant_key_unit_ids={
            str(key): [str(item) for item in values]
            for key, values in payload.get("relevant_key_unit_ids", {}).items()
        },
    )


class SamplePipeline:
    """Execute one formal sample through resumable Stage checkpoints."""

    def __init__(
        self,
        *,
        dataset: Dataset,
        sample_id: int,
        sample_attempt: int,
        run_id: str,
        run_attempt_id: str,
        method_fingerprint: str,
        deployment_id: str,
        run_store: RunStore,
        artifact_store: ArtifactStore,
        judge: Any,
        owner_id: str,
        artifact_dir: str | None = None,
        config: Any = None,
        config_factory: Callable[[], Any] | None = None,
        manifest_path: str | None = None,
        ir_ks: tuple[int, ...] = (10, 40, 50),
        report_metadata: Mapping[str, Any] | None = None,
        memory_store_reuse_result: str | None = None,
        memory_store_reuse_run_id: str | None = None,
        backend_factory: Callable[[Any], AbstractContextManager[MemoryStoreBackends]]
        | None = None,
    ) -> None:
        self.reuse_request = memory_store_reuse_request(
            memory_store_reuse_result, memory_store_reuse_run_id
        )
        if self.reuse_request is not None and config_factory is None:
            raise ValueError("memory store reuse requires config_factory")
        self.dataset = dataset
        self.sample_id = sample_id
        self.sample_attempt = sample_attempt
        self.run_id = run_id
        self.run_attempt_id = run_attempt_id
        self.method_fingerprint = method_fingerprint
        self.deployment_id = deployment_id
        self.run_store = run_store
        self.artifact_store = artifact_store
        self.config = config
        self.config_factory = config_factory
        self.judge = judge
        self.owner_id = owner_id
        self.artifact_dir = artifact_dir
        self.manifest_path = manifest_path
        self.report_metadata = dict(report_metadata or {})
        self.backend_factory = backend_factory or open_memory_store_backends
        self.ir_ks = ir_ks
        self.graph = self._graph()
        self.executor = StageExecutor(run_store, artifact_store, owner_id)
        self.lifecycle = MemoryStoreLifecycle(run_store, artifact_store)

    def _graph(self) -> StageGraph:
        cases = self.dataset.queries()
        if len(cases) != 1:
            raise ValueError("formal Stage pipeline requires exactly one sample query")
        raw = str(cases[0].metadata.get("answer_cutoffs", "50"))
        cutoffs = tuple(
            dict.fromkeys(int(value.strip()) for value in raw.split(",") if value.strip())
        )
        return longmemeval_stage_graph(cutoffs)

    @staticmethod
    def _hash(value: Any) -> str:
        return canonical_sha256(snapshot_value(value))

    def _input_hash(self, *parts: Any) -> str:
        return self._hash({"schema_version": 1, "parts": list(parts)})

    def _stage(
        self,
        name: str,
        input_sha256: str,
        handler,
        metrics: Mapping[str, float] | None = None,
    ):
        return self.executor.execute(
            self.graph,
            name,
            self.run_id,
            self.sample_id,
            self.sample_attempt,
            input_sha256,
            handler,
            metrics=metrics,
        )

    def run(self) -> SamplePipelineResult:
        cases = list(self.dataset.queries())
        if len(cases) != 1:
            raise ValueError("formal Stage pipeline requires exactly one sample query")
        case = cases[0]
        seeds = [
            seed
            for seed in self.dataset.seeds()
            if (seed.scope.org, seed.scope.user)
            == (case.scope.org, case.scope.user)
        ]
        if not seeds:
            raise ValueError("formal Stage pipeline found no seeds for the sample")
        self.run_store.register_run(
            self.run_id,
            self.method_fingerprint,
            self.deployment_id,
            self.run_attempt_id,
            status="running",
        )
        task_id = canonical_sha256(
            {
                "schema_version": 1,
                "run_id": self.run_id,
                "sample_id": self.sample_id,
                "sample_attempt": self.sample_attempt,
                "kind": "longmemeval.sample",
            }
        )
        self.run_store.register_task(
            task_id,
            self.run_id,
            self.sample_id,
            self.sample_attempt,
            "longmemeval.sample",
            sample_task_payload_sha256(self.sample_id, case, seeds),
            status="running",
        )

        allocation = None
        harness: EvalHarness | None = None
        reuse: ResolvedMemoryStoreReuse | None = None
        reference_active = False
        try:
            if self.reuse_request is not None:
                reuse = resolve_memory_store_reuse(
                    self.reuse_request,
                    sample_id=self.sample_id,
                    sut_commit=os.getenv("SUT_COMMIT", ""),
                )
                apply_allocation_to_environment(reuse.allocation)
                case.scope = restore_source_scope(case.scope, reuse.source_scope)
                harness = EvalHarness(
                    config=self.config_factory(),
                    artifact_dir=self.artifact_dir or str(self.artifact_store.root),
                )
                provenance = self._sut_provenance(harness)
                reuse.validate_current_provenance(provenance)
                ingest_hash = self._input_hash(
                    snapshot_value(seeds),
                    snapshot_value(case),
                    provenance,
                    reuse.checkpoint_identity,
                )

                self.run_store.add_memory_store_reference(
                    reuse.memory_store_id,
                    self.run_id,
                    READONLY_REUSE_PURPOSE,
                    active=True,
                )
                reference_active = True

                def import_ingest():
                    live = verify_live_memory_store(reuse, self.backend_factory)
                    return reuse.stage_payload(live)

                ingest = self._stage(
                    "sample.ingest", ingest_hash, import_ingest
                )
                live_measurements = ingest.payload["reuse"]["live_measurements"]
                if ingest.skipped:
                    live_measurements = verify_live_memory_store(
                        reuse, self.backend_factory
                    )
                if self.manifest_path:
                    write_reuse_record(
                        self.manifest_path,
                        reuse,
                        run_id=self.run_id,
                        sample_id=self.sample_id,
                        sample_attempt=self.sample_attempt,
                        live_measurements=live_measurements,
                    )
            else:
                allocation = self._allocation_for_attempt(case.scope)
                harness = EvalHarness(
                    config=self.config,
                    artifact_dir=self.artifact_dir or str(self.artifact_store.root),
                )
                provenance = self._sut_provenance(harness)
                ingest_hash = self._input_hash(snapshot_value(seeds), provenance)
                ingest = self._stage(
                    "sample.ingest",
                    ingest_hash,
                    lambda: self._ingest(harness, seeds, case.scope),
                )
                self._seal_memory_store(allocation, ingest.payload, case.query_id)
            harness.prepare_seed_provenance(seeds)
            harness.hydrate_key2ids(ingest.payload)

            retrieve_hash = self._input_hash(ingest.payload, snapshot_value(case))
            retrieve = self._stage(
                "sample.retrieve",
                retrieve_hash,
                lambda: self._retrieve(harness, case),
            )
            outcome = _case_outcome(retrieve.payload)
            metadata = {
                **outcome.metadata,
                "context_dates": outcome.context_dates,
                "context_message_dates": outcome.context_message_dates,
                "context_event_dates": outcome.context_event_dates,
                "context_session_ids": outcome.context_session_ids,
            }
            answers: dict[int, dict[str, Any]] = {}
            scores: dict[int, float] = {}
            records: dict[int, dict[str, Any]] = {}
            answer_nodes = [
                node for node in self.graph.ordered_nodes() if node.name.startswith("answer@")
            ]
            for node in answer_nodes:
                cutoff = int(node.discriminator)
                answer = self._stage(
                    node.name,
                    self._input_hash(retrieve.payload, cutoff),
                    lambda cutoff=cutoff: self._answer(outcome, metadata, cutoff),
                )
                answers[cutoff] = dict(answer.payload)
            judge_nodes = [
                node for node in self.graph.ordered_nodes() if node.name.startswith("judge@")
            ]
            for node in judge_nodes:
                cutoff = int(node.discriminator)
                judged = self._stage(
                    node.name,
                    self._input_hash(answers[cutoff], cutoff),
                    lambda cutoff=cutoff: self._judge(
                        answers[cutoff], metadata, cutoff
                    ),
                )
                scores[cutoff] = float(judged.payload["score"])
                records[cutoff] = dict(judged.payload["record"])

            finalize_hash = self._input_hash(
                retrieve.payload,
                answers,
                scores,
                provenance,
                self.report_metadata,
            )
            finalized = self._stage(
                "sample.finalize",
                finalize_hash,
                lambda: self._finalize(outcome, scores, records, case.query_id),
            )
            harness.write_scope_artifacts(
                case.scope,
                [case.query_id],
                ingest.payload.get("persisted_units", []),
                ingest.payload.get("observer"),
            )
            self.run_store.set_task_status(task_id, "pending_verification")
            report = finalized.payload
            run_result = self._run_result(report)
            return SamplePipelineResult(
                run_result=run_result,
                qa_records=tuple(finalized.payload.get("qa_records", [])),
                stage_ids=self.graph.execution_ids(
                    self.run_id, self.sample_id, self.sample_attempt
                ),
                memory_store_manifest_path=self.manifest_path or "",
                result_payload=report,
            )
        except Exception as exc:
            if reuse is None and allocation is not None and harness is not None:
                self._seal_failed_attempt(
                    allocation, harness, case.scope, case.query_id, exc
                )
            status = (
                "blocked"
                if getattr(exc, "exit_code", None) == 86
                or type(exc).__name__ == "ContentPolicyRejected"
                else "failed"
            )
            self.run_store.set_task_status(task_id, status)
            raise
        finally:
            if reuse is not None and reference_active:
                self.run_store.add_memory_store_reference(
                    reuse.memory_store_id,
                    self.run_id,
                    READONLY_REUSE_PURPOSE,
                    active=False,
                )

    def _sut_provenance(
        self, harness: EvalHarness | None = None
    ) -> Mapping[str, Any]:
        from ..sut.harness import ADAPTER_CONTRACT_VERSION, PRIVATE_BOUNDARIES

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
            "private_boundaries": list(
                actual.get("private_boundaries", PRIVATE_BOUNDARIES)
            ),
        }

    def _allocation_for_attempt(self, scope):
        import os

        existing = [
            item
            for item in self.lifecycle.list_allocations(self.run_id)
            if item.sample_id == self.sample_id
            and item.sample_attempt == self.sample_attempt
        ]
        if existing:
            allocation = existing[0]
            apply_allocation_to_environment(allocation)
            self.lifecycle.ensure_allocation(allocation)
            return allocation
        allocation = allocation_from_environment(
            run_id=self.run_id,
            sample_id=self.sample_id,
            sample_attempt=self.sample_attempt,
            scope=scope,
            method_fingerprint=self.method_fingerprint,
        )
        self.lifecycle.ensure_allocation(allocation)
        return allocation

    def _ingest(self, harness: EvalHarness, seeds, scope) -> dict[str, Any]:
        with harness.sut.no_source_extraction():
            harness.ingest(seeds)
        persisted = harness.persisted_units(scope)
        harness.sut.assert_no_source(scope, persisted)
        return {
            "key2ids": snapshot_value(harness._key2ids),
            "persisted_units": snapshot_value(persisted),
            "observer": harness._observer.snapshot() if harness._observer else {},
            "provenance": self._sut_provenance(harness),
        }

    def _retrieve(self, harness: EvalHarness, case) -> Mapping[str, Any]:
        return snapshot_value(harness.run_query(case))

    def _answer(self, outcome: CaseOutcome, metadata, cutoff: int):
        if self.judge is None:
            raise RuntimeError("formal Stage pipeline requires an answer/judge adapter")
        return self.judge.answer_cutoff(
            outcome.query_text,
            outcome.expected_answer,
            outcome.contents,
            metadata,
            cutoff,
        )

    def _judge(self, answer: Mapping[str, Any], metadata, cutoff: int):
        if self.judge is None:
            raise RuntimeError("formal Stage pipeline requires an answer/judge adapter")
        score, record = self.judge.judge_answer(dict(answer), metadata)
        return {"score": score, "record": record, "cutoff": cutoff}

    def _finalize(self, outcome, scores, records, query_id: str):
        cutoff_scores = {int(key): float(value) for key, value in scores.items()}
        staged_judge = _StageJudge(cutoff_scores)
        metrics = []
        for factory in (
            ir_metrics(ks=self.ir_ks),
            perf_metrics(),
            qa_accuracy(judge=staged_judge),
        ):
            metrics.extend(factory([outcome]))
        run_result = RunResult(
            dataset=getattr(self.dataset, "name", "dataset"),
            n_queries=1,
            metrics=metrics,
            per_case=[outcome],
            config_summary={},
        )
        cutoff_records = {
            str(cutoff): dict(record)
            for cutoff, record in sorted(records.items())
        }
        primary_cutoff = str(int(outcome.metadata["answer_cutoff"]))
        if primary_cutoff not in cutoff_records:
            raise ValueError(
                f"primary answer cutoff {primary_cutoff} has no QA record"
            )
        qa_record = dict(cutoff_records[primary_cutoff])
        qa_record["cutoffs"] = cutoff_records
        payload = to_json(run_result)
        payload["qa_records"] = [qa_record]
        payload["query_id"] = query_id
        payload["evaluation_protocol"] = {
            **self.report_metadata,
            "run_store_mode": "stage",
            "stage_ids": dict(
                self.graph.execution_ids(
                    self.run_id, self.sample_id, self.sample_attempt
                )
            ),
        }
        return payload

    @staticmethod
    def _run_result(payload: Mapping[str, Any]) -> RunResult:
        metrics = [
            MetricResult(
                name=str(name),
                value=float(item["value"]),
                detail={
                    str(key): float(value)
                    for key, value in item.get("detail", {}).items()
                },
            )
            for name, item in payload.get("metrics", {}).items()
        ]
        cases = [
            CaseOutcome(
                query_id=str(item["query_id"]),
                query_text="",
                ranked_unit_ids=[str(value) for value in item.get("ranked", [])],
                relevant_unit_ids={
                    str(value) for value in item.get("relevant", [])
                },
                contents=[],
                context_dates=[],
                trajectory=[],
                context_session_ids=[
                    [str(session_id) for session_id in session_ids]
                    for session_ids in item.get("context_session_ids", [])
                ],
                memory_retrieval_e2e_wall_ms=float(
                    item.get("memory_retrieval_e2e_wall_ms", 0.0)
                ),
                storage_recall_wall_ms=float(
                    item.get("storage_recall_wall_ms", 0.0)
                ),
                relevant_key_unit_ids={
                    str(key): [str(value) for value in values]
                    for key, values in item.get(
                        "relevant_key_units", {}
                    ).items()
                },
            )
            for item in payload.get("cases", [])
        ]
        return RunResult(
            dataset=str(payload["dataset"]),
            n_queries=int(payload["n_queries"]),
            metrics=metrics,
            per_case=cases,
            config_summary={
                str(key): str(value)
                for key, value in payload.get("config", {}).items()
            },
        )

    def _seal_memory_store(self, allocation, ingest_payload, query_id: str) -> None:
        existing = self.run_store.list_events(self.run_id, "memory_store.sealed")
        if any(
            event.payload.get("memory_store_id") == allocation.memory_store_id
            for event in existing
        ):
            return
        persisted = list(ingest_payload.get("persisted_units", []))
        provenance = dict(ingest_payload.get("provenance", {}))
        with self.backend_factory(allocation) as backends:
            self.lifecycle.seal(
                allocation,
                sut_commit=str(provenance.get("sut_commit", "")),
                adapter_contract_version=str(
                    provenance.get("adapter_contract_version", "")
                ),
                unit_ids=[str(item.get("id", "")) for item in persisted],
                unit_contents=[persisted_unit_content(item) for item in persisted],
                index_manifest={
                    "elasticsearch": list(allocation.elasticsearch.indexes),
                    "milvus": list(allocation.milvus.collections),
                    "query_id": query_id,
                },
                publish_path=self.manifest_path or None,
                redis_client=backends.redis_client,
                elasticsearch_client=backends.elasticsearch_client,
                milvus_client=backends.milvus_client,
            )

    def _seal_failed_attempt(
        self, allocation, harness: EvalHarness, scope, query_id: str, error: BaseException
    ) -> None:
        try:
            persisted = list(harness.persisted_units(scope))
            self._seal_memory_store(
                allocation,
                {
                    "persisted_units": snapshot_value(persisted),
                    "provenance": self._sut_provenance(harness),
                },
                query_id,
            )
        except Exception as seal_error:
            self.run_store.append_event(
                Event(
                    schema_version=1,
                    event_id=str(uuid.uuid4()),
                    event_type="memory_store.seal_failed",
                    actor=EventActor.CONTROL,
                    occurred_at=datetime.now(timezone.utc).isoformat(
                        timespec="microseconds"
                    ),
                    context=EventContext(
                        run_id=self.run_id,
                        sample_id=self.sample_id,
                        sample_attempt=self.sample_attempt,
                    ),
                    payload={
                        "memory_store_id": allocation.memory_store_id,
                        "attempt_error_type": type(error).__name__,
                        "seal_error_type": type(seal_error).__name__,
                        "seal_error": str(seal_error)[:1000],
                    },
                )
            )
