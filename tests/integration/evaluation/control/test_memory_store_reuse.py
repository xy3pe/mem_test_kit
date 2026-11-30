import hashlib
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jiuwen_memory.common.type_def import Scope

from template.evaluation.control.memory_store_lifecycle import (
    MemoryStoreLifecycle,
    allocation_from_environment,
)
from template.evaluation.control.memory_store_reuse import (
    _validate_ingest_payload,
    MemoryStoreReuseError,
    MemoryStoreReuseRequest,
    persisted_unit_content,
    resolve_canonical_history_store_reuse,
    resolve_memory_store_reuse,
)
from template.evaluation.control.canonical_launcher import history_build_path
from template.evaluation.control.sample_pipeline import SamplePipeline
from template.evaluation.control.stage_executor import StageExecutor
from template.evaluation.control.stage_graph import longmemeval_stage_graph
from template.evaluation.contracts.memory_store import manifest_content_sha256
from template.evaluation.contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase as BenchmarkQueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from template.evaluation.contracts.specs import canonical_sha256
from template.evaluation.core.types import CaseOutcome, Dataset, MemorySeed, QueryCase
from template.evaluation.storage.artifact_store import ArtifactStore
from template.evaluation.storage.evaluation_jobs import EvaluationJobStore
from template.evaluation.storage.run_store import RunStore
from template.evaluation.sut.observer import snapshot_value


class _Redis:
    def __init__(self, count=1):
        self.count = count

    def scan_iter(self, match, count):
        return iter(
            [f"{match.rstrip('*')}memory-{index}" for index in range(self.count)]
        )

    def memory_usage(self, key):
        return 10


class _Indices:
    def __init__(self, count=1, error=""):
        self.count = count
        self.error = error

    def stats(self, index):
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


class _Milvus:
    def __init__(self, count=1):
        self.count = count

    def get_collection_stats(self, collection_name):
        return {"row_count": self.count}


def _backend_factory(redis_count=1, elasticsearch_count=1, milvus_count=1):
    @contextmanager
    def factory(allocation):
        yield SimpleNamespace(
            redis_client=_Redis(redis_count),
            elasticsearch_client=SimpleNamespace(
                indices=_Indices(elasticsearch_count)
            ),
            milvus_client=_Milvus(milvus_count),
        )

    return factory


class _Dataset(Dataset):
    name = "longmemeval"

    def __init__(self, org="treatment-org"):
        self.scope = Scope(org=org, user="question-1")
        self._seed = MemorySeed(
            "seed-1",
            "memory",
            self.scope,
            tags=["s1"],
            source_session_id="s1",
            answer_session_ids=("s1",),
            question_type="single-session-user",
        )
        self._query = QueryCase(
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

    def seeds(self):
        return [self._seed]

    def queries(self):
        return [self._query]


class _SUT:
    def __init__(self):
        self.adapter_contract_version = "test-v1"
        self.no_source_calls = 0

    def no_source_extraction(self):
        self.no_source_calls += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def assert_no_source(self, scope, units):
        return None

    def provenance(self):
        return {
            "sut_commit": os.environ["SUT_COMMIT"],
            "adapter_contract_version": self.adapter_contract_version,
            "private_boundaries": [],
        }


class _Observer:
    def snapshot(self):
        return {
            "schema_version": 2,
            "extraction_count": 0,
            "retrieval_count": 0,
            "stage_count": 0,
            "extractions": [],
            "retrievals": [],
            "stages": [],
        }


class _TreatmentHarness:
    instances = []

    def __init__(self, config=None, artifact_dir=None):
        self.config = config
        self.calls = {"ingest": 0, "search": 0, "artifacts": 0}
        self.sut = _SUT()
        self._observer = _Observer()
        self.hydrated = {}
        self.seen_scope = None
        self.seen_extraction_snapshot = None
        self.seen_persisted_units = None
        type(self).instances.append(self)

    def ingest(self, seeds):
        self.calls["ingest"] += 1
        raise AssertionError("read-only reuse must not ingest")

    def hydrate_key2ids(self, payload):
        self.hydrated = dict(payload.get("key2ids", {}))

    def prepare_seed_provenance(self, seeds):
        return None

    def persisted_units(self, scope):
        raise AssertionError("read-only reuse must not list persisted units")

    def run_query(self, case):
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
        self, scope, query_ids, persisted_units, extraction_snapshot=None
    ):
        self.calls["artifacts"] += 1
        self.seen_scope = scope
        self.seen_persisted_units = list(persisted_units)
        self.seen_extraction_snapshot = extraction_snapshot


class _FailingTreatmentHarness(_TreatmentHarness):
    def run_query(self, case):
        self.calls["search"] += 1
        raise RuntimeError("retrieve failed")


class _AdapterMismatchHarness(_TreatmentHarness):
    def __init__(self, config=None, artifact_dir=None):
        super().__init__(config=config, artifact_dir=artifact_dir)
        self.sut = _SUT()
        self.sut.adapter_contract_version = "test-v2"


class _Judge:
    def answer_cutoff(self, query, expected, contexts, metadata, cutoff):
        return {
            "question": query,
            "gold_answer": expected,
            "model_answer": f"answer-{cutoff}",
            "answer_cutoff": cutoff,
        }

    def judge_answer(self, record, metadata):
        return 1.0, {
            **record,
            "judge_output": "yes",
            "judge_parsed": True,
            "score": 1.0,
        }


def _ingest_payload(persisted_units, source_commit):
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


class MemoryStoreReuseTests(unittest.TestCase):
    def setUp(self):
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
                "MEM2_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM2_MILVUS_COLLECTION": "baseline_c2",
                "MEM2_MILVUS_COLLECTION_L0": "baseline_c0",
                "MEM2_MILVUS_COLLECTION_L1": "baseline_c1",
                "SUT_COMMIT": self.source_commit,
            },
            clear=False,
        )
        self.env.start()
        _TreatmentHarness.instances.clear()
        self._build_baseline()

    def tearDown(self):
        self.env.stop()
        self.temporary.cleanup()

    def _build_baseline(self):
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
        self.allocation = lifecycle.ensure_allocation(
            self._allocation(sample_attempt=1)
        )
        self.manifest = lifecycle.seal(
            self.allocation,
            sut_commit=self.source_commit,
            adapter_contract_version="test-v1",
            unit_ids=["unit-1"],
            unit_contents=["memory"],
            index_manifest={"indexes": ["baseline"]},
            redis_client=_Redis(),
            elasticsearch_client=SimpleNamespace(indices=_Indices()),
            milvus_client=_Milvus(),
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
            graph,
            "sample.ingest",
            self.source_run_id,
            1,
            1,
            hashlib.sha256(b"baseline-ingest").hexdigest(),
            lambda: payload,
        )
        self.source_store.register_task(
            hashlib.sha256(b"baseline-task").hexdigest(),
            self.source_run_id,
            1,
            1,
            "longmemeval.sample",
            hashlib.sha256(b"baseline-payload").hexdigest(),
            status="succeeded",
        )
        self.source_store.set_run_status(self.source_run_id, "completed")
        self.source_event_count = len(self.source_store.list_events(self.source_run_id))
        self.source_stage_count = len(
            self.source_store.list_stage_states(self.source_run_id)
        )

    def _allocation(self, sample_attempt):
        from template.evaluation.control.memory_store_lifecycle import (
            allocation_from_environment,
        )

        return allocation_from_environment(
            run_id=self.source_run_id,
            sample_id=1,
            sample_attempt=sample_attempt,
            scope=_Dataset(org="baseline-org").scope,
            method_fingerprint="a" * 64,
        )

    def _treatment_environment(self, sut_commit=None):
        os.environ.update(
            {
                "REDIS_URL": "redis://127.0.0.1:6379/4",
                "ES_URL": "http://127.0.0.1:9200",
                "ES_FULLTEXT_INDEX": "treatment_l2",
                "ES_FULLTEXT_INDEX_L0": "treatment_l0",
                "ES_FULLTEXT_INDEX_L1": "treatment_l1",
                "MEM2_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM2_MILVUS_COLLECTION": "treatment_c2",
                "MEM2_MILVUS_COLLECTION_L0": "treatment_c0",
                "MEM2_MILVUS_COLLECTION_L1": "treatment_c1",
                "SUT_COMMIT": sut_commit or self.source_commit,
            }
        )

    def _pipeline(
        self, backend_factory=None, manifest_path=None, config_factory=None
    ):
        config_factory = config_factory or (lambda: None)
        return SamplePipeline(
            dataset=_Dataset(),
            sample_id=1,
            sample_attempt=1,
            run_id="treatment-run",
            run_attempt_id="1",
            method_fingerprint="f" * 64,
            deployment_id="deployment",
            run_store=self.treatment_store,
            artifact_store=self.treatment_artifacts,
            judge=_Judge(),
            owner_id="worker-1",
            config_factory=config_factory,
            backend_factory=backend_factory or _backend_factory(),
            manifest_path=manifest_path,
            memory_store_reuse_result=str(self.baseline_root),
            memory_store_reuse_run_id=self.source_run_id,
        )

    def _treatment_stores(self):
        self.treatment_store = RunStore(self.root / "treatment/runtime/run_store.sqlite3")
        self.treatment_artifacts = ArtifactStore(self.root / "treatment/artifacts")

    def test_treatment_imports_baseline_ingest_and_uses_source_scope_and_locators(self):
        self._treatment_stores()
        self._treatment_environment()
        manifest_path = self.root / "treatment/memory_store_manifest.json"
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ):
            result = self._pipeline(manifest_path=manifest_path).run()

        harness = _TreatmentHarness.instances[-1]
        self.assertEqual(len(result.run_result.per_case), 1)
        self.assertEqual(harness.calls["ingest"], 0)
        self.assertEqual(harness.calls["search"], 1)
        self.assertEqual(harness.hydrated, {"seed-1": ["unit-1"]})
        self.assertEqual(harness.seen_scope.org, "baseline-org")
        self.assertEqual(harness.seen_scope.user, "question-1")
        self.assertEqual(
            harness.seen_extraction_snapshot["extraction_count"], 1
        )
        self.assertEqual(harness.seen_persisted_units[0]["id"], "unit-1")
        self.assertIn("127.0.0.1:6379/3", os.environ["REDIS_URL"])
        self.assertEqual(os.environ["ES_FULLTEXT_INDEX"], "baseline_l2")
        self.assertEqual(os.environ["MEM2_MILVUS_COLLECTION"], "baseline_c2")
        self.assertEqual(
            self.treatment_store.list_events("treatment-run", "memory_store.allocated"),
            (),
        )
        self.assertEqual(
            self.treatment_store.list_events("treatment-run", "memory_store.sealed"),
            (),
        )
        self.assertEqual(
            self.treatment_store.list_active_memory_store_references(), ()
        )
        staged_ingest = next(
            state
            for state in self.treatment_store.list_stage_states("treatment-run")
            if state.stage_name == "sample.ingest"
        )
        payload = self.treatment_artifacts.read_json(staged_ingest.result.artifacts[0])
        self.assertEqual(
            payload["reuse"]["memory_store_id"], self.allocation.memory_store_id
        )
        self.assertEqual(
            payload["reuse"]["source_ingest_artifact_sha256"],
            self._source_artifact_sha256(),
        )
        self.assertEqual(payload["reuse"]["source_run_status"], "completed")
        reuse_record = manifest_path.read_text(encoding="utf-8")
        self.assertIn('"kind": "readonly_reuse"', reuse_record)
        self.assertEqual(
            len(self.source_store.list_events(self.source_run_id)),
            self.source_event_count,
        )
        self.assertEqual(
            len(self.source_store.list_stage_states(self.source_run_id)),
            self.source_stage_count,
        )

    def test_reuse_reloads_sut_config_after_source_locators_are_applied(self):
        self._treatment_stores()
        self._treatment_environment()
        sentinel = object()
        observed = {}

        def config_factory():
            observed.update(
                {
                    "redis": os.environ["REDIS_URL"],
                    "es": os.environ["ES_FULLTEXT_INDEX"],
                    "milvus": os.environ["MEM2_MILVUS_COLLECTION"],
                }
            )
            return sentinel

        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ):
            self._pipeline(config_factory=config_factory).run()

        self.assertIn("127.0.0.1:6379/3", observed["redis"])
        self.assertEqual(observed["es"], "baseline_l2")
        self.assertEqual(observed["milvus"], "baseline_c2")
        self.assertIs(_TreatmentHarness.instances[-1].config, sentinel)

    def test_resume_revalidates_live_store_without_reingest(self):
        self._treatment_stores()
        self._treatment_environment()
        measurements = {"count": 0}

        @contextmanager
        def counting_factory(allocation):
            measurements["count"] += 1
            yield SimpleNamespace(
                redis_client=_Redis(),
                elasticsearch_client=SimpleNamespace(indices=_Indices()),
                milvus_client=_Milvus(),
            )

        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ):
            first = self._pipeline(backend_factory=counting_factory).run()
            second = self._pipeline(backend_factory=counting_factory).run()

        self.assertEqual(measurements["count"], 2)
        self.assertEqual(
            [instance.calls["ingest"] for instance in _TreatmentHarness.instances],
            [0, 0],
        )
        self.assertEqual(
            [instance.calls["search"] for instance in _TreatmentHarness.instances],
            [1, 0],
        )
        self.assertEqual(second.qa_records, first.qa_records)
        self.assertEqual(
            self.treatment_store.list_active_memory_store_references(), ()
        )

    def test_resume_fails_closed_when_reused_store_becomes_empty(self):
        self._treatment_stores()
        self._treatment_environment()
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ):
            self._pipeline().run()
            with self.assertRaisesRegex(MemoryStoreReuseError, "Elasticsearch"):
                self._pipeline(
                    backend_factory=_backend_factory(elasticsearch_count=0)
                ).run()

        self.assertEqual(_TreatmentHarness.instances[-1].calls["search"], 0)
        self.assertEqual(
            self.treatment_store.list_tasks("treatment-run")[0].status,
            "failed",
        )

    def _source_artifact_sha256(self):
        state = next(
            item
            for item in self.source_store.list_stage_states(self.source_run_id)
            if item.stage_name == "sample.ingest"
        )
        return state.result.artifacts[0].sha256

    def test_live_store_measurement_fails_closed(self):
        self._treatment_stores()
        self._treatment_environment()
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ), self.assertRaisesRegex(MemoryStoreReuseError, "Elasticsearch"):
            self._pipeline(
                backend_factory=_backend_factory(elasticsearch_count=0)
            ).run()

        self.assertEqual(
            self.treatment_store.list_tasks("treatment-run")[0].status,
            "failed",
        )
        self.assertEqual(
            self.treatment_store.list_events("treatment-run", "memory_store.allocated"),
            (),
        )

    def test_segmented_persisted_content_matches_canonical_manifest_hash(self):
        segmented = [
            {
                "id": "unit-1",
                "segments": [{"content": "memory", "source": "text"}],
            }
        ]

        payload, compatibility = _validate_ingest_payload(
            _ingest_payload(segmented, self.source_commit), self.manifest
        )

        self.assertEqual(compatibility, "canonical")
        self.assertEqual(
            persisted_unit_content(payload["persisted_units"][0]), "memory"
        )

    def test_legacy_segmented_empty_hash_is_accepted_exactly(self):
        segmented = [
            {
                "id": "unit-1",
                "segments": [{"content": "memory", "source": "text"}],
            }
        ]
        legacy_manifest = replace(
            self.manifest,
            content_sha256=manifest_content_sha256([""]),
        )

        _, compatibility = _validate_ingest_payload(
            _ingest_payload(segmented, self.source_commit), legacy_manifest
        )

        self.assertEqual(compatibility, "legacy-segmented-empty-hash")

    def test_segmented_content_hash_mismatch_remains_fail_closed(self):
        segmented = [
            {
                "id": "unit-1",
                "segments": [{"content": "memory", "source": "text"}],
            }
        ]
        mismatched_manifest = replace(
            self.manifest,
            content_sha256=manifest_content_sha256(["different"]),
        )

        with self.assertRaisesRegex(MemoryStoreReuseError, "contents do not match"):
            _validate_ingest_payload(
                _ingest_payload(segmented, self.source_commit),
                mismatched_manifest,
            )

    def test_observer_stage_count_must_match_snapshot_stages(self):
        payload = _ingest_payload(
            [{"id": "unit-1", "content": "memory"}],
            self.source_commit,
        )
        payload["observer"]["stage_count"] = 1

        with self.assertRaisesRegex(MemoryStoreReuseError, "stage_count"):
            _validate_ingest_payload(payload, self.manifest)

    def test_incomplete_manifest_requires_successful_live_measurement(self):
        lifecycle = MemoryStoreLifecycle(self.source_store, self.source_artifacts)
        lifecycle.seal(
            self.allocation,
            sut_commit=self.source_commit,
            adapter_contract_version="test-v1",
            unit_ids=["unit-1"],
            unit_contents=["memory"],
            index_manifest={"indexes": ["baseline"]},
            redis_client=_Redis(),
            elasticsearch_client=SimpleNamespace(
                indices=_Indices(error="index is temporarily unavailable")
            ),
            milvus_client=_Milvus(),
        )
        self._treatment_stores()
        self._treatment_environment()
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ):
            result = self._pipeline().run()
        self.assertEqual(len(result.run_result.per_case), 1)
        self.assertEqual(_TreatmentHarness.instances[-1].calls["ingest"], 0)

    def test_incomplete_manifest_uses_runtime_elasticsearch_endpoint(self):
        lifecycle = MemoryStoreLifecycle(self.source_store, self.source_artifacts)
        lifecycle.seal(
            self.allocation,
            sut_commit=self.source_commit,
            adapter_contract_version="test-v1",
            unit_ids=["unit-1"],
            unit_contents=["memory"],
            index_manifest={"indexes": ["baseline"]},
            redis_client=_Redis(),
            elasticsearch_client=SimpleNamespace(
                indices=_Indices(error="index is temporarily unavailable")
            ),
            milvus_client=_Milvus(),
        )
        os.environ["ES_URL"] = "http://127.0.0.1:9300"

        reuse = resolve_memory_store_reuse(
            MemoryStoreReuseRequest(self.baseline_root, self.source_run_id),
            sample_id=1,
            sut_commit=self.source_commit,
        )

        self.assertEqual(
            reuse.manifest.allocation.elasticsearch.endpoint_identity,
            "http://127.0.0.1:9200",
        )
        self.assertEqual(
            reuse.allocation.elasticsearch.endpoint_identity,
            "http://127.0.0.1:9300",
        )
        self.assertEqual(
            reuse.locator_adjustments["elasticsearch"]["from"],
            "http://127.0.0.1:9200",
        )

    def test_retrieval_failure_releases_readonly_reference(self):
        self._treatment_stores()
        self._treatment_environment()
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _FailingTreatmentHarness,
        ), self.assertRaisesRegex(RuntimeError, "retrieve failed"):
            self._pipeline().run()

        self.assertEqual(
            self.treatment_store.list_active_memory_store_references(), ()
        )
        self.assertEqual(
            self.treatment_store.list_events("treatment-run", "memory_store.sealed"),
            (),
        )

    def test_source_sut_commit_must_match_treatment(self):
        self._treatment_stores()
        self._treatment_environment(sut_commit="c" * 40)
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ), self.assertRaisesRegex(MemoryStoreReuseError, "SUT commit"):
            self._pipeline().run()

        self.assertEqual(_TreatmentHarness.instances, [])

    def test_failed_source_run_can_reuse_its_succeeded_sample(self):
        self.source_store.set_run_status(self.source_run_id, "failed")
        self._treatment_stores()
        self._treatment_environment()

        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ):
            result = self._pipeline().run()

        self.assertEqual(len(result.run_result.per_case), 1)
        self.assertEqual(_TreatmentHarness.instances[-1].calls["ingest"], 0)
        staged_ingest = next(
            state
            for state in self.treatment_store.list_stage_states("treatment-run")
            if state.stage_name == "sample.ingest"
        )
        payload = self.treatment_artifacts.read_json(
            staged_ingest.result.artifacts[0]
        )
        self.assertEqual(payload["reuse"]["source_run_status"], "failed")

    def test_non_terminal_source_run_is_rejected(self):
        self.source_store.set_run_status(self.source_run_id, "running")
        self._treatment_stores()
        self._treatment_environment()

        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _TreatmentHarness,
        ), self.assertRaisesRegex(MemoryStoreReuseError, "terminal completed or failed"):
            self._pipeline().run()

        self.assertEqual(_TreatmentHarness.instances, [])

    def test_canonical_history_reuse_resolves_only_successful_sealed_build(self):
        root = self.root / "canonical-source"
        run_id = "canonical-source-run"
        history_id = "longmemeval:h1"
        event = HistoryEvent(
            event_id="event-1",
            turn_id="turn-1",
            session_id="session-1",
            role="user",
            content="memory",
        )
        history = HistoryCase(
            history_id=history_id,
            dataset_id="longmemeval",
            source_version="source-v1",
            context_profile_id="full",
            scope_org="longmemeval",
            scope_user="question-1",
            events=(event,),
        )
        query = BenchmarkQueryCase(
            query_id="longmemeval:q1",
            history_id=history_id,
            question="question",
            canonical_family=TaskFamily.SINGLE_FACT_RECALL,
            raw_family="single-session-user",
            response_contract=ResponseContract.OPEN_ENDED,
            evaluation=EvaluationSpec(
                profile_id="fixture-v1",
                qa_prompt_profile_id="daily-native-v1",
            ),
            evidence_event_ids=("event-1",),
            answer_session_ids=("session-1",),
        )
        counts = {"single_fact_recall": 1}
        bundle = SelectedBenchmarkBundle(
            source_id="longmemeval",
            source_version="source-v1",
            mapping_version="mapping-v1",
            context_profile=ContextProfile("full", "full", None),
            sampling_algorithm_version="query-first-balanced-v2",
            histories=(history,),
            queries=(query,),
            diagnostics=SelectionDiagnostics(
                requested_query_count_by_family=counts,
                eligible_query_count_by_family=counts,
                actual_query_count_by_family=counts,
                candidate_history_count_by_family=counts,
                selected_history_count_by_family=counts,
                selected_history_count=1,
                history_reuse_count=0,
                sampling_algorithm_version="query-first-balanced-v2",
                mapping_version="mapping-v1",
                context_profile_id="full",
                random_tie_break_digest="a" * 64,
            ),
        )
        store = RunStore(root / "run-store.sqlite3")
        artifacts = ArtifactStore(root / "artifacts")
        store.register_run(
            run_id,
            "a" * 64,
            "deployment",
            "1",
            status="running",
        )
        jobs = EvaluationJobStore(store)
        jobs.enqueue_bundle(run_id, bundle)
        job = jobs.claim(run_id, "worker", 30)
        self.assertEqual((job.kind, job.history_id), ("history_build", history_id))

        allocation = allocation_from_environment(
            run_id=run_id,
            sample_id=7,
            sample_attempt=1,
            scope=Scope(org="eval:source:longmemeval", user="question-1"),
            method_fingerprint="a" * 64,
            purpose="canonical_history_build",
        )
        lifecycle = MemoryStoreLifecycle(store, artifacts)
        lifecycle.ensure_allocation(allocation)
        manifest = lifecycle.seal(
            allocation,
            sut_commit=self.source_commit,
            adapter_contract_version="test-v1",
            unit_ids=["unit-1"],
            unit_contents=["memory"],
            index_manifest={"indexes": ["source"]},
            redis_client=_Redis(),
            elasticsearch_client=SimpleNamespace(indices=_Indices()),
            milvus_client=_Milvus(),
        )
        artifacts.put_json(
            "canonical/selection.json",
            {
                "schema_version": 1,
                "history_sample_ids": {history_id: 7},
            },
        )
        artifacts.put_json(
            "canonical/histories/"
            + canonical_sha256(
                {"schema_version": 1, "history_id": history_id}
            )
            + ".json",
            {
                "schema_version": 2,
                "history": {
                    **snapshot_value(history),
                },
                "sample_id": 7,
            },
        )
        artifacts.put_json(
            history_build_path(history_id),
            {
                "schema_version": 2,
                "history_id": history_id,
                "sample_id": 7,
                "key2ids": {"event-1": ["unit-1"]},
                "key_sessions": {"event-1": ["session-1"]},
                "persisted_units": [{"id": "unit-1", "content": "memory"}],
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
                    "sut_commit": self.source_commit,
                    "adapter_contract_version": "test-v1",
                    "private_boundaries": [],
                },
                "allocation": snapshot_value(allocation),
                "manifest_sha256": canonical_sha256(manifest),
                "add_infer": True,
                "seeded_event_count": 1,
            },
        )
        metrics_path = (
            root
            / "experiment/canonical-worker/history_build"
            / job.job_id
            / "add_metrics.json"
        )
        metrics_path.parent.mkdir(parents=True)
        metrics_path.write_text(
            json.dumps(
                {
                    "history_id": history_id,
                    "source_id": "longmemeval",
                    "status": "completed",
                    "wall_ms": 10.0,
                    "turns": [],
                    "usage": {},
                }
            ),
            encoding="utf-8",
        )
        jobs.finish(job, "succeeded")
        store.set_run_status(run_id, "completed")

        reuse = resolve_canonical_history_store_reuse(
            root,
            source_run_id=run_id,
            history_id=history_id,
            expected_history_sha256=canonical_sha256(history),
            sut_commit=self.source_commit,
        )

        self.assertEqual(reuse.memory_store_id, allocation.memory_store_id)
        self.assertEqual(snapshot_value(reuse.allocation), snapshot_value(allocation))
        self.assertEqual(reuse.source_job_id, job.job_id)
        self.assertEqual(reuse.source_sample_id, 7)
        self.assertEqual(reuse.content_hash_compatibility, "canonical")
        self.assertEqual(reuse.source_add_metrics["status"], "completed")
        self.assertEqual(
            reuse.evidence({"redis": 1})["source_run_status"],
            "completed",
        )

    def test_current_adapter_contract_must_match_source(self):
        self._treatment_stores()
        self._treatment_environment()
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _AdapterMismatchHarness,
        ), self.assertRaisesRegex(MemoryStoreReuseError, "adapter contract"):
            self._pipeline().run()

        self.assertEqual(
            self.treatment_store.list_active_memory_store_references(), ()
        )


if __name__ == "__main__":
    unittest.main()
