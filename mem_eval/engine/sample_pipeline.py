"""Formal single-sample resumable Stage pipeline for LongMemEval."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from mem_eval.common.contracts.dataset_types import (
    CaseOutcome,
    DatasetQueryCase,
    MemorySeed,
    RunResult,
)
from mem_eval.common.contracts.memory_store import MemoryStoreAllocation
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.lifecycle import (
    READONLY_REUSE_PURPOSE,
    AllocationEnvironmentSpec,
    MemoryStoreLifecycle,
    ResolvedMemoryStoreReuse,
    ReuseRecordContext,
    allocation_from_environment,
    apply_allocation_to_environment,
    memory_store_reuse_request,
    resolve_memory_store_reuse,
    restore_source_scope,
    verify_live_memory_store,
    write_reuse_record,
)
from mem_eval.engine.sample_pipeline_stages import (
    BackendFactory,
    FinalizeStageInput,
    SamplePipelineConfig,
    SamplePipelineResult,
    SealAttemptContext,
    build_finalize_payload,
    case_outcome_from_payload,
    register_sample_run_and_task,
    run_result_from_payload,
    run_result_to_json,
    sample_task_payload_sha256,
    seal_failed_attempt,
    seal_memory_store,
    stage_nodes_by_prefix,
    sut_provenance,
)
from mem_eval.engine.stage_executor import (
    StageExecutionRequest,
    StageExecutionResult,
    StageExecutor,
)
from mem_eval.engine.stage_graph import StageGraph, longmemeval_stage_graph
from mem_eval.sut.backend_clients import open_memory_store_backends
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.observer import snapshot_value


@dataclass
class _AttemptRuntimeState:
    allocation: MemoryStoreAllocation | None = None
    harness: EvalHarness | None = None
    reuse: ResolvedMemoryStoreReuse | None = None
    reference_active: bool = False


class SamplePipeline:
    """Execute one formal sample through resumable Stage checkpoints."""

    def __init__(
        self,
        pipeline_config: SamplePipelineConfig | None = None,
        **overrides: Any,
    ) -> None:
        if pipeline_config is not None and overrides:
            raise ValueError("pass either pipeline_config or keyword overrides, not both")
        cfg = pipeline_config if pipeline_config is not None else SamplePipelineConfig(**overrides)
        self.reuse_request = memory_store_reuse_request(
            cfg.memory_store_reuse_result,
            cfg.memory_store_reuse_run_id,
        )
        if self.reuse_request is not None and cfg.config_factory is None:
            raise ValueError("memory store reuse requires config_factory")
        self._cfg = cfg
        self.report_metadata = dict(cfg.report_metadata or {})
        self.backend_factory: BackendFactory = cfg.backend_factory or open_memory_store_backends
        self.graph = self._build_graph()
        self.executor = StageExecutor(cfg.run_store, cfg.artifact_store, cfg.owner_id)
        self.lifecycle = MemoryStoreLifecycle(cfg.run_store, cfg.artifact_store)

    def _build_graph(self) -> StageGraph:
        cases = self._cfg.dataset.queries()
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
        handler: Callable[[], Any],
        metrics: Mapping[str, float] | None = None,
    ) -> StageExecutionResult:
        request = StageExecutionRequest(
            graph=self.graph,
            stage_name=name,
            run_id=self._cfg.run_id,
            sample_id=self._cfg.sample_id,
            sample_attempt=self._cfg.sample_attempt,
            input_sha256=input_sha256,
            metrics=metrics,
        )
        return self.executor.execute(request, handler)

    def _seal_context(self) -> SealAttemptContext:
        return SealAttemptContext(
            run_id=self._cfg.run_id,
            sample_id=self._cfg.sample_id,
            sample_attempt=self._cfg.sample_attempt,
            run_store=self._cfg.run_store,
            lifecycle=self.lifecycle,
            backend_factory=self.backend_factory,
            manifest_path=self._cfg.manifest_path,
        )

    def _resolve_case_and_seeds(self) -> tuple[DatasetQueryCase, list[MemorySeed]]:
        cases = list(self._cfg.dataset.queries())
        if len(cases) != 1:
            raise ValueError("formal Stage pipeline requires exactly one sample query")
        case = cases[0]
        target_scope = (case.scope.org, case.scope.user)
        seeds = [
            seed
            for seed in self._cfg.dataset.seeds()
            if (seed.scope.org, seed.scope.user) == target_scope
        ]
        if not seeds:
            raise ValueError("formal Stage pipeline found no seeds for the sample")
        return case, seeds

    def _allocation_for_attempt(self, scope: Any) -> MemoryStoreAllocation:
        cfg = self._cfg
        existing = [
            item
            for item in self.lifecycle.list_allocations(cfg.run_id)
            if item.sample_id == cfg.sample_id and item.sample_attempt == cfg.sample_attempt
        ]
        if existing:
            allocation = existing[0]
            apply_allocation_to_environment(allocation)
            self.lifecycle.ensure_allocation(allocation)
            return allocation
        spec = AllocationEnvironmentSpec(
            run_id=cfg.run_id,
            sample_id=cfg.sample_id,
            sample_attempt=cfg.sample_attempt,
            scope=scope,
            method_fingerprint=cfg.method_fingerprint,
        )
        allocation = allocation_from_environment(spec)
        self.lifecycle.ensure_allocation(allocation)
        return allocation

    def _run_reused_ingest(
        self,
        case: DatasetQueryCase,
        seeds: Sequence[MemorySeed],
        state: _AttemptRuntimeState,
    ) -> tuple[StageExecutionResult, Mapping[str, Any]]:
        cfg = self._cfg
        if self.reuse_request is None or cfg.config_factory is None:
            raise ValueError("memory store reuse requires reuse_request and config_factory")
        reuse = resolve_memory_store_reuse(
            self.reuse_request,
            sample_id=cfg.sample_id,
            sut_commit=os.getenv("SUT_COMMIT", ""),
        )
        state.reuse = reuse
        apply_allocation_to_environment(reuse.allocation)
        case.scope = restore_source_scope(case.scope, reuse.source_scope)
        harness = EvalHarness(
            config=cfg.config_factory(),
            artifact_dir=cfg.artifact_dir or str(cfg.artifact_store.root),
        )
        state.harness = harness
        provenance = sut_provenance(harness)
        reuse.validate_current_provenance(provenance)
        ingest_hash = self._input_hash(
            snapshot_value(seeds), snapshot_value(case), provenance, reuse.checkpoint_identity
        )
        cfg.run_store.add_memory_store_reference(
            reuse.memory_store_id, cfg.run_id, READONLY_REUSE_PURPOSE, active=True
        )
        state.reference_active = True

        def import_ingest() -> dict[str, Any]:
            return reuse.stage_payload(verify_live_memory_store(reuse, self.backend_factory))

        ingest = self._stage("sample.ingest", ingest_hash, import_ingest)
        live_measurements = ingest.payload["reuse"]["live_measurements"]
        if ingest.skipped:
            live_measurements = verify_live_memory_store(reuse, self.backend_factory)
        if cfg.manifest_path:
            context = ReuseRecordContext(
                run_id=cfg.run_id,
                sample_id=cfg.sample_id,
                sample_attempt=cfg.sample_attempt,
                live_measurements=live_measurements,
            )
            write_reuse_record(cfg.manifest_path, reuse, context)
        return ingest, provenance

    def _run_fresh_ingest(
        self,
        case: DatasetQueryCase,
        seeds: Sequence[MemorySeed],
        state: _AttemptRuntimeState,
    ) -> tuple[StageExecutionResult, Mapping[str, Any]]:
        cfg = self._cfg
        allocation = self._allocation_for_attempt(case.scope)
        state.allocation = allocation
        harness = EvalHarness(
            config=cfg.config,
            artifact_dir=cfg.artifact_dir or str(cfg.artifact_store.root),
        )
        state.harness = harness
        provenance = sut_provenance(harness)
        ingest_hash = self._input_hash(snapshot_value(seeds), provenance)
        ingest = self._stage(
            "sample.ingest", ingest_hash, lambda: self._ingest(harness, seeds, case.scope)
        )
        seal_memory_store(self._seal_context(), allocation, ingest.payload, case.query_id)
        return ingest, provenance

    def _run_answer_and_judge_stages(
        self,
        retrieve_payload: Mapping[str, Any],
        outcome: CaseOutcome,
    ) -> tuple[dict[int, dict[str, Any]], dict[int, float], dict[int, dict[str, Any]]]:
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
        for node in stage_nodes_by_prefix(self.graph, "answer@"):
            cutoff = int(node.discriminator)
            answer = self._stage(
                node.name,
                self._input_hash(retrieve_payload, cutoff),
                partial(self._answer, outcome, metadata, cutoff),
            )
            answers[cutoff] = dict(answer.payload)
        for node in stage_nodes_by_prefix(self.graph, "judge@"):
            cutoff = int(node.discriminator)
            judged = self._stage(
                node.name,
                self._input_hash(answers[cutoff], cutoff),
                partial(self._judge, answers[cutoff], metadata, cutoff),
            )
            scores[cutoff] = float(judged.payload["score"])
            records[cutoff] = dict(judged.payload["record"])
        return answers, scores, records

    def _run_post_ingest(
        self,
        harness: EvalHarness,
        case: DatasetQueryCase,
        ingest_payload: Mapping[str, Any],
        provenance: Mapping[str, Any],
    ) -> StageExecutionResult:
        retrieve_hash = self._input_hash(ingest_payload, snapshot_value(case))
        retrieve = self._stage(
            "sample.retrieve", retrieve_hash, lambda: snapshot_value(harness.run_query(case))
        )
        outcome = case_outcome_from_payload(retrieve.payload)
        answers, scores, records = self._run_answer_and_judge_stages(retrieve.payload, outcome)
        finalize_hash = self._input_hash(
            retrieve.payload, answers, scores, provenance, self.report_metadata
        )
        stage_ids = self.graph.execution_ids(
            self._cfg.run_id, self._cfg.sample_id, self._cfg.sample_attempt
        )
        finalize_input = FinalizeStageInput(
            dataset_name=getattr(self._cfg.dataset, "name", "dataset"),
            ir_ks=self._cfg.ir_ks,
            report_metadata=self.report_metadata,
            stage_ids=stage_ids,
            outcome=outcome,
            scores=scores,
            records=records,
            query_id=case.query_id,
        )
        return self._stage(
            "sample.finalize", finalize_hash, lambda: build_finalize_payload(finalize_input)
        )

    def run(self) -> SamplePipelineResult:
        """Execute all sample stages idempotently and return the finalized sample result."""
        cfg = self._cfg
        case, seeds = self._resolve_case_and_seeds()
        task_id = register_sample_run_and_task(cfg, case, seeds)
        state = _AttemptRuntimeState()
        try:
            if self.reuse_request is not None:
                ingest, provenance = self._run_reused_ingest(case, seeds, state)
            else:
                ingest, provenance = self._run_fresh_ingest(case, seeds, state)
            if state.harness is None:
                raise RuntimeError("ingest phase did not initialize EvalHarness")
            state.harness.prepare_seed_provenance(seeds)
            state.harness.hydrate_key2ids(ingest.payload)
            finalized = self._run_post_ingest(state.harness, case, ingest.payload, provenance)
            state.harness.write_scope_artifacts(
                case.scope,
                [case.query_id],
                ingest.payload.get("persisted_units", []),
                ingest.payload.get("observer"),
            )
            cfg.run_store.set_task_status(task_id, "pending_verification")
            report = finalized.payload
            return SamplePipelineResult(
                run_result=run_result_from_payload(report),
                qa_records=tuple(report.get("qa_records", [])),
                stage_ids=self.graph.execution_ids(cfg.run_id, cfg.sample_id, cfg.sample_attempt),
                memory_store_manifest_path=str(cfg.manifest_path) if cfg.manifest_path else "",
                result_payload=report,
            )
        except Exception as exc:
            if state.reuse is None and state.allocation is not None and state.harness is not None:
                seal_failed_attempt(
                    self._seal_context(),
                    state.allocation,
                    state.harness,
                    case.scope,
                    (case.query_id, exc),
                )
            is_blocked = (
                getattr(exc, "exit_code", None) == 86
                or exc.__class__.__name__ == "ContentPolicyRejected"
            )
            cfg.run_store.set_task_status(task_id, "blocked" if is_blocked else "failed")
            raise
        finally:
            if state.reuse is not None and state.reference_active:
                cfg.run_store.add_memory_store_reference(
                    state.reuse.memory_store_id, cfg.run_id, READONLY_REUSE_PURPOSE, active=False
                )

    @staticmethod
    def _ingest(harness: EvalHarness, seeds: Sequence[MemorySeed], scope: Any) -> dict[str, Any]:
        harness.ingest(seeds)
        persisted = harness.persisted_units(scope)
        observer = getattr(harness, "_observer", None)
        return {
            "key2ids": snapshot_value(getattr(harness, "_key2ids", {})),
            "persisted_units": snapshot_value(persisted),
            "observer": observer.snapshot() if observer is not None else {},
            "provenance": sut_provenance(harness),
        }

    def _answer(self, outcome: CaseOutcome, metadata: Mapping[str, Any], cutoff: int) -> Any:
        if self._cfg.judge is None:
            raise RuntimeError("formal Stage pipeline requires an answer/judge adapter")
        return self._cfg.judge.answer_cutoff(
            outcome.query_text, outcome.expected_answer, outcome.contents, metadata, cutoff
        )

    def _judge(
        self, answer: Mapping[str, Any], metadata: Mapping[str, Any], cutoff: int
    ) -> dict[str, Any]:
        if self._cfg.judge is None:
            raise RuntimeError("formal Stage pipeline requires an answer/judge adapter")
        score, record = self._cfg.judge.judge_answer(dict(answer), metadata)
        return {"score": score, "record": record, "cutoff": cutoff}

    @staticmethod
    def _run_result(payload: Mapping[str, Any]) -> RunResult:
        return run_result_from_payload(payload)


__all__ = [
    "BackendFactory",
    "EvalHarness",
    "FinalizeStageInput",
    "SamplePipeline",
    "SamplePipelineConfig",
    "SamplePipelineResult",
    "SealAttemptContext",
    "build_finalize_payload",
    "case_outcome_from_payload",
    "run_result_from_payload",
    "run_result_to_json",
    "sample_task_payload_sha256",
]
