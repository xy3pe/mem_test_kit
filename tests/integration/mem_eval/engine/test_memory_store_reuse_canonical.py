"""Integration tests for ingest payload hashing, incomplete manifests, and canonical reuse."""

from __future__ import annotations

import json
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from mem_eval.common.contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from mem_eval.common.contracts.dataset_types import DatasetScope
from mem_eval.common.contracts.memory_store import manifest_content_sha256
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.launcher import history_build_path
from mem_eval.engine.lifecycle import (
    AllocationEnvironmentSpec,
    CanonicalHistoryReuseQuery,
    MemoryStoreLifecycle,
    MemoryStoreReuseError,
    MemoryStoreReuseRequest,
    SealStoreRequest,
    StoreBackendClients,
    allocation_from_environment,
    persisted_unit_content,
    resolve_canonical_history_store_reuse,
    resolve_memory_store_reuse,
    validate_ingest_payload,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.observer import snapshot_value
from tests.integration.mem_eval.engine._reuse_helpers import (
    FakeIndices,
    FakeMilvus,
    FakeRedis,
    MemoryStoreReuseTestCase,
    TreatmentHarness,
    make_ingest_payload,
)

_HARNESS_TARGET = "mem_eval.engine.sample_pipeline.EvalHarness"


class MemoryStoreReuseCanonicalTests(MemoryStoreReuseTestCase):
    """Verify payload hash validation, incomplete manifest overrides, and canonical reuse."""

    def test_segmented_persisted_content_matches_canonical_manifest_hash(self) -> None:
        segmented = [
            {
                "id": "unit-1",
                "segments": [{"content": "memory", "source": "text"}],
            }
        ]

        payload, compatibility = validate_ingest_payload(
            make_ingest_payload(segmented, self.source_commit),
            self.manifest,
        )

        self.assertEqual(compatibility, "canonical")
        self.assertEqual(persisted_unit_content(payload["persisted_units"][0]), "memory")

    def test_legacy_segmented_empty_hash_is_accepted_exactly(self) -> None:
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

        _, compatibility = validate_ingest_payload(
            make_ingest_payload(segmented, self.source_commit),
            legacy_manifest,
        )

        self.assertEqual(compatibility, "legacy-segmented-empty-hash")

    def test_segmented_content_hash_mismatch_remains_fail_closed(self) -> None:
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
            validate_ingest_payload(
                make_ingest_payload(segmented, self.source_commit),
                mismatched_manifest,
            )

    def test_observer_stage_count_must_match_snapshot_stages(self) -> None:
        payload = make_ingest_payload(
            [{"id": "unit-1", "content": "memory"}],
            self.source_commit,
        )
        payload["observer"]["stage_count"] = 1

        with self.assertRaisesRegex(MemoryStoreReuseError, "stage_count"):
            validate_ingest_payload(payload, self.manifest)

    def test_incomplete_manifest_requires_successful_live_measurement(self) -> None:
        lifecycle = MemoryStoreLifecycle(self.source_store, self.source_artifacts)
        lifecycle.seal(
            self.allocation,
            SealStoreRequest(
                sut_commit=self.source_commit,
                adapter_contract_version="test-v1",
                unit_ids=["unit-1"],
                unit_contents=["memory"],
                index_manifest={"indexes": ["baseline"]},
                clients=StoreBackendClients(
                    redis_client=FakeRedis(),
                    elasticsearch_client=SimpleNamespace(
                        indices=FakeIndices(error="index is temporarily unavailable")
                    ),
                    milvus_client=FakeMilvus(),
                ),
            ),
        )
        self._treatment_stores()
        self._treatment_environment()
        with patch(_HARNESS_TARGET, TreatmentHarness):
            result = self._pipeline().run()
        self.assertEqual(len(result.run_result.per_case), 1)
        self.assertEqual(TreatmentHarness.instances[-1].calls["ingest"], 0)

    def test_incomplete_manifest_uses_runtime_elasticsearch_endpoint(self) -> None:
        lifecycle = MemoryStoreLifecycle(self.source_store, self.source_artifacts)
        lifecycle.seal(
            self.allocation,
            SealStoreRequest(
                sut_commit=self.source_commit,
                adapter_contract_version="test-v1",
                unit_ids=["unit-1"],
                unit_contents=["memory"],
                index_manifest={"indexes": ["baseline"]},
                clients=StoreBackendClients(
                    redis_client=FakeRedis(),
                    elasticsearch_client=SimpleNamespace(
                        indices=FakeIndices(error="index is temporarily unavailable")
                    ),
                    milvus_client=FakeMilvus(),
                ),
            ),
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

    def test_canonical_history_reuse_resolves_only_successful_sealed_build(self) -> None:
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
        query = QueryCase(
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
        store.register_run(run_id, "a" * 64, "deployment", "1", status="running")
        jobs = EvaluationJobStore(store)
        jobs.enqueue_bundle(run_id, bundle)
        job = jobs.claim(run_id, "worker", 30)
        self.assertIsNotNone(job)
        if job is None:
            self.fail("expected canonical history_build job")
        self.assertEqual((job.kind, job.history_id), ("history_build", history_id))

        allocation = allocation_from_environment(
            AllocationEnvironmentSpec(
                run_id=run_id,
                sample_id=7,
                sample_attempt=1,
                scope=DatasetScope(org="eval:source:longmemeval", user="question-1"),
                method_fingerprint="a" * 64,
                purpose="canonical_history_build",
            )
        )
        lifecycle = MemoryStoreLifecycle(store, artifacts)
        lifecycle.ensure_allocation(allocation)
        manifest = lifecycle.seal(
            allocation,
            SealStoreRequest(
                sut_commit=self.source_commit,
                adapter_contract_version="test-v1",
                unit_ids=["unit-1"],
                unit_contents=["memory"],
                index_manifest={"indexes": ["source"]},
                clients=StoreBackendClients(
                    redis_client=FakeRedis(),
                    elasticsearch_client=SimpleNamespace(indices=FakeIndices()),
                    milvus_client=FakeMilvus(),
                ),
            ),
        )
        artifacts.put_json(
            "canonical/selection.json",
            {
                "schema_version": 1,
                "history_sample_ids": {history_id: 7},
            },
        )
        history_digest = canonical_sha256({"schema_version": 1, "history_id": history_id})
        artifacts.put_json(
            f"canonical/histories/{history_digest}.json",
            {
                "schema_version": 2,
                "history": {**snapshot_value(history)},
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
            root / "experiment/canonical-worker/history_build" / job.job_id / "add_metrics.json"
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
            CanonicalHistoryReuseQuery(
                source_result_root=root,
                source_run_id=run_id,
                history_id=history_id,
                expected_history_sha256=canonical_sha256(history),
                sut_commit=self.source_commit,
            )
        )

        self.assertEqual(reuse.memory_store_id, allocation.memory_store_id)
        self.assertEqual(snapshot_value(reuse.allocation), snapshot_value(allocation))
        self.assertEqual(reuse.source_job_id, job.job_id)
        self.assertEqual(reuse.source_sample_id, 7)
        self.assertEqual(reuse.content_hash_compatibility, "canonical")
        self.assertEqual(reuse.source_add_metrics["status"], "completed")
        self.assertEqual(reuse.evidence({"redis": 1})["source_run_status"], "completed")


if __name__ == "__main__":
    unittest.main()
