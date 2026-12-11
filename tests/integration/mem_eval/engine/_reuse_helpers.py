"""Shared offline fixtures and baseline builder for memory-store reuse integration tests."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mem_eval.common.contracts.dataset_types import (
    CaseOutcome,
    Dataset,
    DatasetQueryCase,
    DatasetScope,
    MemorySeed,
)
from mem_eval.common.contracts.memory_store import MemoryStoreAllocation
from mem_eval.engine.lifecycle import (
    AllocationEnvironmentSpec,
    MemoryStoreLifecycle,
    SealStoreRequest,
    StoreBackendClients,
    allocation_from_environment,
)
from mem_eval.engine.sample_pipeline import SamplePipeline, SamplePipelineConfig
from mem_eval.engine.stage_executor import StageExecutionRequest, StageExecutor
from mem_eval.engine.stage_graph import longmemeval_stage_graph
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore


class FakeRedis:
    """In-memory Redis backend stub reporting deterministic scoped keys."""

    def __init__(self, count: int = 1) -> None:
        self.count = count

    def scan_iter(self, match: str, count: int) -> Iterator[str]:
        del count
        return iter([f"{match.rstrip('*')}memory-{index}" for index in range(self.count)])

    @staticmethod
    def memory_usage(key: str) -> int:
        del key
        return 10


class FakeIndices:
    """In-memory Elasticsearch indices stub with optional failure injection."""

    def __init__(self, count: int = 1, error: str = "") -> None:
        self.count = count
        self.error = error

    def stats(self, index: Any) -> dict[str, Any]:
        del index
        if self.error:
            raise RuntimeError(self.error)
        return {
            "_all": {
                "total": {
                    "docs": {"count": self.count},
                    "store": {"size_in_bytes": self.count * 20},
                }
            }
        }


class FakeMilvus:
    """In-memory Milvus stub returning a configured row count."""

    def __init__(self, count: int = 1) -> None:
        self.count = count

    def get_collection_stats(self, collection_name: str) -> dict[str, int]:
        del collection_name
        return {"row_count": self.count}


def make_backend_factory(
    *,
    redis_count: int = 1,
    elasticsearch_count: int = 1,
    milvus_count: int = 1,
) -> Callable[[MemoryStoreAllocation], Any]:
    """Create a context-manager backend factory returning stubbed Redis/ES/Milvus clients."""

    @contextmanager
    def factory(target_allocation: MemoryStoreAllocation) -> Iterator[SimpleNamespace]:
        del target_allocation
        yield SimpleNamespace(
            redis_client=FakeRedis(redis_count),
            elasticsearch_client=SimpleNamespace(indices=FakeIndices(elasticsearch_count)),
            milvus_client=FakeMilvus(milvus_count),
        )

    return factory


class FixtureDataset(Dataset):
    """Minimal single-seed, single-query offline dataset."""

    name = "longmemeval"

    def __init__(self, org: str = "treatment-org") -> None:
        self.scope = DatasetScope(org=org, user="question-1")
        self._seed = MemorySeed(
            "seed-1",
            "memory",
            self.scope,
            tags=["s1"],
            source_session_id="s1",
            answer_session_ids=("s1",),
            question_type="single-session-user",
        )
        self._query = DatasetQueryCase(
            query_id="question-1",
            text="question",
            scope=self.scope,
            relevant_keys={"seed-1"},
            expected_answer="answer",
            top_k=50,
            metadata={
                "query_id": "question-1",
                "question_type": "single-session-user",
                "answer_session_ids": "s1",
                "answer_cutoffs": "10",
                "answer_cutoff": "10",
            },
        )

    def seeds(self) -> Sequence[MemorySeed]:
        return [self._seed]

    def queries(self) -> Sequence[DatasetQueryCase]:
        return [self._query]


class FakeSUT:
    """Minimal SUT adapter stub recording read-only provenance."""

    def __init__(self) -> None:
        self.adapter_contract_version = "test-v1"
        self.no_source_calls = 0

    def no_source_extraction(self) -> FakeSUT:
        self.no_source_calls += 1
        return self

    def __enter__(self) -> FakeSUT:
        return self

    def __exit__(self, *args: object) -> bool:
        _ = self
        del args
        return False

    @staticmethod
    def assert_no_source(scope: Any, units: Any) -> None:
        del scope, units

    def provenance(self) -> dict[str, Any]:
        return {
            "sut_commit": os.environ["SUT_COMMIT"],
            "adapter_contract_version": self.adapter_contract_version,
            "private_boundaries": [],
        }


class FakeObserver:
    """Minimal observer stub returning an empty schema-v2 snapshot."""

    @staticmethod
    def snapshot() -> dict[str, Any]:
        return {
            "schema_version": 2,
            "extraction_count": 0,
            "retrieval_count": 0,
            "stage_count": 0,
            "extractions": [],
            "retrievals": [],
            "stages": [],
        }


class TreatmentHarness:
    """Offline ``EvalHarness`` test double that forbids ingest on read-only reuse."""

    instances: list[TreatmentHarness] = []

    def __init__(self, config: Any = None, artifact_dir: Any = None) -> None:
        del artifact_dir
        self.config = config
        self.calls = {"ingest": 0, "search": 0, "artifacts": 0}
        self.sut = FakeSUT()
        self._observer = FakeObserver()
        self.hydrated: dict[str, Any] = {}
        self.seen_scope: Any = None
        self.seen_extraction_snapshot: Any = None
        self.seen_persisted_units: list[Any] | None = None
        self.allow_persisted_read = False
        TreatmentHarness.instances.append(self)

    def ingest(self, seeds: Sequence[MemorySeed]) -> None:
        del seeds
        self.calls["ingest"] += 1
        raise AssertionError("read-only reuse must not ingest")

    def hydrate_key2ids(self, payload: Mapping[str, Any]) -> None:
        self.hydrated = dict(payload.get("key2ids", {}))

    @staticmethod
    def prepare_seed_provenance(seeds: Sequence[MemorySeed]) -> None:
        del seeds

    def persisted_units(self, scope: Any) -> list[Any]:
        del scope
        if self.allow_persisted_read:
            return []
        raise AssertionError("read-only reuse must not list persisted units")

    def run_query(self, case: DatasetQueryCase) -> CaseOutcome:
        self.calls["search"] += 1
        self.seen_scope = case.scope
        return CaseOutcome(
            query_id=case.query_id,
            query_text=case.text,
            ranked_unit_ids=["unit-1"],
            relevant_unit_ids={"unit-1"},
            contents=["memory"],
            context_dates=[""],
            trajectory=[],
            context_session_ids=[["s1"]],
            memory_retrieval_e2e_wall_ms=1.0,
            storage_recall_wall_ms=0.5,
            expected_answer="answer",
            metadata=dict(case.metadata),
            relevant_key_unit_ids={"s1": ["unit-1"]},
        )

    def write_scope_artifacts(
        self,
        scope: Any,
        query_ids: Sequence[str],
        persisted_units: Sequence[Any],
        extraction_snapshot: Any = None,
    ) -> None:
        del query_ids
        self.calls["artifacts"] += 1
        self.seen_scope = scope
        self.seen_persisted_units = list(persisted_units)
        self.seen_extraction_snapshot = extraction_snapshot


class FailingTreatmentHarness(TreatmentHarness):
    """Treatment harness double whose retrieval stage raises ``RuntimeError``."""

    fail_search: bool = True

    def run_query(self, case: DatasetQueryCase) -> CaseOutcome:
        if self.fail_search:
            self.calls["search"] += 1
            raise RuntimeError("retrieve failed")
        return super().run_query(case)


class AdapterMismatchHarness(TreatmentHarness):
    """Treatment harness double with a mismatched SUT adapter contract version."""

    def __init__(self, config: Any = None, artifact_dir: Any = None) -> None:
        super().__init__(config=config, artifact_dir=artifact_dir)
        self.sut = FakeSUT()
        self.sut.adapter_contract_version = "test-v2"


class FakeJudge:
    """Offline answer/judge stub returning deterministic passing scores."""

    @staticmethod
    def answer_cutoff(
        query: str,
        expected: str,
        contexts: Sequence[str],
        metadata: Mapping[str, Any],
        cutoff: int,
    ) -> dict[str, Any]:
        del contexts, metadata
        return {
            "question": query,
            "gold_answer": expected,
            "model_answer": f"answer-{cutoff}",
            "answer_cutoff": cutoff,
        }

    @staticmethod
    def judge_answer(
        record: Mapping[str, Any],
        metadata: Mapping[str, Any],
    ) -> tuple[float, dict[str, Any]]:
        del metadata
        return 1.0, {
            **record,
            "judge_output": "yes",
            "judge_parsed": True,
            "score": 1.0,
        }


def make_ingest_payload(
    persisted_units: list[dict[str, Any]],
    source_commit: str,
) -> dict[str, Any]:
    """Build a valid schema-v2 ingest artifact payload for payload validation tests."""
    return {
        "key2ids": {"seed-1": ["unit-1"]},
        "persisted_units": persisted_units,
        "observer": {
            "schema_version": 2,
            "extraction_count": 0,
            "retrieval_count": 0,
            "stage_count": 0,
            "extractions": [],
            "retrievals": [],
            "stages": [],
        },
        "provenance": {
            "sut_commit": source_commit,
            "adapter_contract_version": "test-v1",
            "private_boundaries": [],
        },
    }


class MemoryStoreReuseTestCase(unittest.TestCase):
    """Base test case provisioning a sealed baseline run and treatment helpers."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.baseline_root = self.root / "baseline"
        self.source_run_id = "baseline-run"
        self.source_commit = "b" * 40
        self.env = patch.dict(
            os.environ,
            {
                "REDIS_URL": "redis://127.0.0.1:6379/3",
                "ES_URL": "http://127.0.0.1:9200",
                "ES_FULLTEXT_INDEX": "baseline_l2",
                "ES_FULLTEXT_INDEX_L0": "baseline_l0",
                "ES_FULLTEXT_INDEX_L1": "baseline_l1",
                "MEM_EVAL_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM_EVAL_MILVUS_COLLECTION": "baseline_c2",
                "MEM_EVAL_MILVUS_COLLECTION_L0": "baseline_c0",
                "MEM_EVAL_MILVUS_COLLECTION_L1": "baseline_c1",
                "SUT_COMMIT": self.source_commit,
            },
            clear=False,
        )
        self.env.start()
        TreatmentHarness.instances.clear()
        self.treatment_store: RunStore | None = None
        self.treatment_artifacts: ArtifactStore | None = None
        self._build_baseline()

    def tearDown(self) -> None:
        self.env.stop()
        self.temporary.cleanup()

    def _build_baseline(self) -> None:
        self.source_store = RunStore(self.baseline_root / "runtime/run_store.sqlite3")
        self.source_artifacts = ArtifactStore(self.baseline_root / "artifacts")
        self.source_store.register_run(
            self.source_run_id,
            "a" * 64,
            "deployment",
            "1",
            status="running",
        )
        lifecycle = MemoryStoreLifecycle(self.source_store, self.source_artifacts)
        self.allocation = lifecycle.ensure_allocation(self._allocation(sample_attempt=1))
        self.manifest = lifecycle.seal(
            self.allocation,
            SealStoreRequest(
                sut_commit=self.source_commit,
                adapter_contract_version="test-v1",
                unit_ids=["unit-1"],
                unit_contents=["memory"],
                index_manifest={"indexes": ["baseline"]},
                clients=StoreBackendClients(
                    redis_client=FakeRedis(),
                    elasticsearch_client=SimpleNamespace(indices=FakeIndices()),
                    milvus_client=FakeMilvus(),
                ),
            ),
        )
        observer = {
            "schema_version": 2,
            "extraction_count": 1,
            "retrieval_count": 0,
            "stage_count": 0,
            "extractions": [
                {
                    "context": {
                        "sample_id": "question-1",
                        "stage": "extraction",
                        "seed_key": "seed-1",
                    },
                    "observation": {
                        "candidates": [{"content": "memory"}],
                        "memory_units": [{"id": "unit-1", "content": "memory"}],
                    },
                }
            ],
            "retrievals": [],
            "stages": [],
        }
        payload = {
            "key2ids": {"seed-1": ["unit-1"]},
            "persisted_units": [{"id": "unit-1", "content": "memory"}],
            "observer": observer,
            "provenance": {
                "sut_commit": self.source_commit,
                "adapter_contract_version": "test-v1",
                "private_boundaries": [],
            },
        }
        graph = longmemeval_stage_graph((10,))
        StageExecutor(self.source_store, self.source_artifacts, "baseline-worker").execute(
            StageExecutionRequest(
                graph=graph,
                stage_name="sample.ingest",
                run_id=self.source_run_id,
                sample_id=1,
                sample_attempt=1,
                input_sha256=hashlib.sha256(b"baseline-ingest").hexdigest(),
            ),
            lambda: payload,
        )
        self.source_store.register_task(
            hashlib.sha256(b"baseline-task").hexdigest(),
            self.source_run_id,
            1,
            1,
            kind="longmemeval.sample",
            payload_sha256=hashlib.sha256(b"baseline-payload").hexdigest(),
            status="succeeded",
        )
        self.source_store.set_run_status(self.source_run_id, "completed")
        self.source_event_count = len(self.source_store.list_events(self.source_run_id))
        self.source_stage_count = len(self.source_store.list_stage_states(self.source_run_id))

    def _allocation(self, sample_attempt: int) -> MemoryStoreAllocation:
        return allocation_from_environment(
            AllocationEnvironmentSpec(
                run_id=self.source_run_id,
                sample_id=1,
                sample_attempt=sample_attempt,
                scope=FixtureDataset(org="baseline-org").scope,
                method_fingerprint="a" * 64,
            )
        )

    def _treatment_environment(self, sut_commit: str | None = None) -> None:
        os.environ.update(
            {
                "REDIS_URL": "redis://127.0.0.1:6379/4",
                "ES_URL": "http://127.0.0.1:9200",
                "ES_FULLTEXT_INDEX": "treatment_l2",
                "ES_FULLTEXT_INDEX_L0": "treatment_l0",
                "ES_FULLTEXT_INDEX_L1": "treatment_l1",
                "MEM_EVAL_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM_EVAL_MILVUS_COLLECTION": "treatment_c2",
                "MEM_EVAL_MILVUS_COLLECTION_L0": "treatment_c0",
                "MEM_EVAL_MILVUS_COLLECTION_L1": "treatment_c1",
                "SUT_COMMIT": sut_commit or self.source_commit,
            }
        )

    def _treatment_stores(self) -> tuple[RunStore, ArtifactStore]:
        store = RunStore(self.root / "treatment/runtime/run_store.sqlite3")
        artifacts = ArtifactStore(self.root / "treatment/artifacts")
        self.treatment_store = store
        self.treatment_artifacts = artifacts
        return store, artifacts

    def _pipeline(
        self,
        *,
        backend_factory: Callable[[MemoryStoreAllocation], Any] | None = None,
        manifest_path: str | Path | None = None,
        config_factory: Callable[[], Any] | None = None,
    ) -> SamplePipeline:
        if self.treatment_store is None or self.treatment_artifacts is None:
            raise AssertionError("call _treatment_stores() before _pipeline()")
        return SamplePipeline(
            SamplePipelineConfig(
                dataset=FixtureDataset(),
                sample_id=1,
                sample_attempt=1,
                run_id="treatment-run",
                run_attempt_id="1",
                method_fingerprint="f" * 64,
                deployment_id="deployment",
                run_store=self.treatment_store,
                artifact_store=self.treatment_artifacts,
                judge=FakeJudge(),
                owner_id="worker-1",
                config_factory=config_factory or (lambda: None),
                backend_factory=backend_factory or make_backend_factory(),
                manifest_path=manifest_path,
                memory_store_reuse_result=str(self.baseline_root),
                memory_store_reuse_run_id=self.source_run_id,
            )
        )

    def _source_artifact_sha256(self) -> str:
        state = next(
            item
            for item in self.source_store.list_stage_states(self.source_run_id)
            if item.stage_name == "sample.ingest"
        )
        if state.result is None:
            raise AssertionError("expected baseline sample.ingest result")
        return state.result.artifacts[0].sha256
