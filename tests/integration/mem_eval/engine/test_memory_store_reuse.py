"""Integration tests for ``SamplePipeline`` read-only memory-store reuse and fail-closed checks."""

from __future__ import annotations

import os
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from mem_eval.common.contracts.memory_store import MemoryStoreAllocation
from mem_eval.engine.lifecycle import MemoryStoreReuseError
from tests.integration.mem_eval.engine._reuse_helpers import (
    AdapterMismatchHarness,
    FailingTreatmentHarness,
    FakeIndices,
    FakeMilvus,
    FakeRedis,
    MemoryStoreReuseTestCase,
    TreatmentHarness,
    make_backend_factory,
)

_HARNESS_TARGET = "mem_eval.engine.sample_pipeline.EvalHarness"


class MemoryStoreReusePipelineTests(MemoryStoreReuseTestCase):
    """Verify read-only baseline store reuse across SamplePipeline runs, resumes, and failures."""

    def test_treatment_imports_baseline_ingest_and_uses_source_scope_and_locators(self) -> None:
        treatment_store, treatment_artifacts = self._treatment_stores()
        self._treatment_environment()
        manifest_path = self.root / "treatment/memory_store_manifest.json"
        with patch(_HARNESS_TARGET, TreatmentHarness):
            result = self._pipeline(manifest_path=manifest_path).run()

        harness = TreatmentHarness.instances[-1]
        self.assertEqual(len(result.run_result.per_case), 1)
        self.assertEqual(harness.calls["ingest"], 0)
        self.assertEqual(harness.calls["search"], 1)
        self.assertEqual(harness.hydrated, {"seed-1": ["unit-1"]})
        self.assertEqual(harness.seen_scope.org, "baseline-org")
        self.assertEqual(harness.seen_scope.user, "question-1")
        self.assertEqual(harness.seen_extraction_snapshot["extraction_count"], 1)
        self.assertIsNotNone(harness.seen_persisted_units)
        if harness.seen_persisted_units is None:
            self.fail("expected persisted units passed to write_scope_artifacts")
        self.assertEqual(harness.seen_persisted_units[0]["id"], "unit-1")
        self.assertIn("127.0.0.1:6379/3", os.environ["REDIS_URL"])
        self.assertEqual(os.environ["ES_FULLTEXT_INDEX"], "baseline_l2")
        self.assertEqual(os.environ["MEM_EVAL_MILVUS_COLLECTION"], "baseline_c2")
        self.assertEqual(
            treatment_store.list_events("treatment-run", "memory_store.allocated"),
            (),
        )
        self.assertEqual(
            treatment_store.list_events("treatment-run", "memory_store.sealed"),
            (),
        )
        self.assertEqual(treatment_store.list_active_memory_store_references(), ())
        staged_ingest = next(
            state
            for state in treatment_store.list_stage_states("treatment-run")
            if state.stage_name == "sample.ingest"
        )
        self.assertIsNotNone(staged_ingest.result)
        if staged_ingest.result is None:
            self.fail("expected staged ingest result")
        payload = treatment_artifacts.read_json(staged_ingest.result.artifacts[0])
        self.assertEqual(payload["reuse"]["memory_store_id"], self.allocation.memory_store_id)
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

    def test_reuse_reloads_sut_config_after_source_locators_are_applied(self) -> None:
        self._treatment_stores()
        self._treatment_environment()
        sentinel = object()
        observed: dict[str, str] = {}

        def config_factory() -> object:
            observed.update(
                {
                    "redis": os.environ["REDIS_URL"],
                    "es": os.environ["ES_FULLTEXT_INDEX"],
                    "milvus": os.environ["MEM_EVAL_MILVUS_COLLECTION"],
                }
            )
            return sentinel

        with patch(_HARNESS_TARGET, TreatmentHarness):
            self._pipeline(config_factory=config_factory).run()

        self.assertIn("127.0.0.1:6379/3", observed["redis"])
        self.assertEqual(observed["es"], "baseline_l2")
        self.assertEqual(observed["milvus"], "baseline_c2")
        self.assertIs(TreatmentHarness.instances[-1].config, sentinel)

    def test_resume_revalidates_live_store_without_reingest(self) -> None:
        treatment_store, _ = self._treatment_stores()
        self._treatment_environment()
        measurements = {"count": 0}

        @contextmanager
        def counting_factory(target_allocation: MemoryStoreAllocation) -> Iterator[SimpleNamespace]:
            del target_allocation
            measurements["count"] += 1
            yield SimpleNamespace(
                redis_client=FakeRedis(),
                elasticsearch_client=SimpleNamespace(indices=FakeIndices()),
                milvus_client=FakeMilvus(),
            )

        with patch(_HARNESS_TARGET, TreatmentHarness):
            first = self._pipeline(backend_factory=counting_factory).run()
            second = self._pipeline(backend_factory=counting_factory).run()

        self.assertEqual(measurements["count"], 2)
        self.assertEqual([inst.calls["ingest"] for inst in TreatmentHarness.instances], [0, 0])
        self.assertEqual([inst.calls["search"] for inst in TreatmentHarness.instances], [1, 0])
        self.assertEqual(second.qa_records, first.qa_records)
        self.assertEqual(treatment_store.list_active_memory_store_references(), ())

    def test_resume_fails_closed_when_reused_store_becomes_empty(self) -> None:
        treatment_store, _ = self._treatment_stores()
        self._treatment_environment()
        with patch(_HARNESS_TARGET, TreatmentHarness):
            self._pipeline().run()
            with self.assertRaisesRegex(MemoryStoreReuseError, "Elasticsearch"):
                self._pipeline(backend_factory=make_backend_factory(elasticsearch_count=0)).run()

        self.assertEqual(TreatmentHarness.instances[-1].calls["search"], 0)
        self.assertEqual(treatment_store.list_tasks("treatment-run")[0].status, "failed")

    def test_live_store_measurement_fails_closed(self) -> None:
        treatment_store, _ = self._treatment_stores()
        self._treatment_environment()
        with (
            patch(_HARNESS_TARGET, TreatmentHarness),
            self.assertRaisesRegex(MemoryStoreReuseError, "Elasticsearch"),
        ):
            self._pipeline(backend_factory=make_backend_factory(elasticsearch_count=0)).run()

        self.assertEqual(treatment_store.list_tasks("treatment-run")[0].status, "failed")
        self.assertEqual(
            treatment_store.list_events("treatment-run", "memory_store.allocated"),
            (),
        )

    def test_retrieval_failure_releases_readonly_reference(self) -> None:
        treatment_store, _ = self._treatment_stores()
        self._treatment_environment()
        with (
            patch(_HARNESS_TARGET, FailingTreatmentHarness),
            self.assertRaisesRegex(RuntimeError, "retrieve failed"),
        ):
            self._pipeline().run()

        self.assertEqual(treatment_store.list_active_memory_store_references(), ())
        self.assertEqual(
            treatment_store.list_events("treatment-run", "memory_store.sealed"),
            (),
        )

    def test_source_sut_commit_must_match_treatment(self) -> None:
        self._treatment_stores()
        self._treatment_environment(sut_commit="c" * 40)
        with (
            patch(_HARNESS_TARGET, TreatmentHarness),
            self.assertRaisesRegex(MemoryStoreReuseError, "SUT commit"),
        ):
            self._pipeline().run()

        self.assertEqual(TreatmentHarness.instances, [])

    def test_failed_source_run_can_reuse_its_succeeded_sample(self) -> None:
        self.source_store.set_run_status(self.source_run_id, "failed")
        treatment_store, treatment_artifacts = self._treatment_stores()
        self._treatment_environment()

        with patch(_HARNESS_TARGET, TreatmentHarness):
            result = self._pipeline().run()

        self.assertEqual(len(result.run_result.per_case), 1)
        self.assertEqual(TreatmentHarness.instances[-1].calls["ingest"], 0)
        staged_ingest = next(
            state
            for state in treatment_store.list_stage_states("treatment-run")
            if state.stage_name == "sample.ingest"
        )
        self.assertIsNotNone(staged_ingest.result)
        if staged_ingest.result is None:
            self.fail("expected staged ingest result")
        payload = treatment_artifacts.read_json(staged_ingest.result.artifacts[0])
        self.assertEqual(payload["reuse"]["source_run_status"], "failed")

    def test_non_terminal_source_run_is_rejected(self) -> None:
        self.source_store.set_run_status(self.source_run_id, "running")
        self._treatment_stores()
        self._treatment_environment()

        with (
            patch(_HARNESS_TARGET, TreatmentHarness),
            self.assertRaisesRegex(MemoryStoreReuseError, "terminal completed or failed"),
        ):
            self._pipeline().run()

        self.assertEqual(TreatmentHarness.instances, [])

    def test_current_adapter_contract_must_match_source(self) -> None:
        treatment_store, _ = self._treatment_stores()
        self._treatment_environment()
        with (
            patch(_HARNESS_TARGET, AdapterMismatchHarness),
            self.assertRaisesRegex(MemoryStoreReuseError, "adapter contract"),
        ):
            self._pipeline().run()

        self.assertEqual(treatment_store.list_active_memory_store_references(), ())


if __name__ == "__main__":
    unittest.main()
