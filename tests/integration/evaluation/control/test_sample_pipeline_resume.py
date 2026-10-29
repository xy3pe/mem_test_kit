import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jiuwen_memory.common.type_def import Scope

from template.evaluation.control.run_status import accept_completed_sample
from template.evaluation.control.sample_pipeline import SamplePipeline
from template.evaluation.core.types import CaseOutcome, Dataset, MemorySeed, QueryCase
from template.evaluation.storage.artifact_store import ArtifactStore
from template.evaluation.storage.run_store import RunStore


class _Redis:
    def scan_iter(self, match, count):
        return iter([f"{match.rstrip('*')}memory"])

    def memory_usage(self, key):
        return 10


class _Indices:
    def stats(self, index):
        return {
            "_all": {
                "total": {
                    "docs": {"count": 1},
                    "store": {"size_in_bytes": 20},
                }
            }
        }


class _Milvus:
    def get_collection_stats(self, collection_name):
        return {"row_count": 1}


@contextmanager
def _backend_factory(allocation):
    yield SimpleNamespace(
        redis_client=_Redis(),
        elasticsearch_client=SimpleNamespace(indices=_Indices()),
        milvus_client=_Milvus(),
    )


class _Dataset(Dataset):
    name = "longmemeval"

    def __init__(self):
        self.scope = Scope(org="org", user="question-1")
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
                "answer_cutoffs": "10,20",
                "answer_cutoff": "10",
            },
        )

    def seeds(self):
        return [self._seed]

    def queries(self):
        return [self._query]


class _SUT:
    def no_source_extraction(self):
        class _Context:
            def __enter__(self):
                return None

            def __exit__(self, *args):
                return False
        return _Context()

    def assert_no_source(self, scope, units):
        return None


class _Observer:
    def snapshot(self):
        return {"extraction_count": 1, "retrieval_count": 1}


class _Harness:
    instances = []

    def __init__(self, config=None, artifact_dir=None):
        self.calls = {"ingest": 0, "search": 0, "artifacts": 0}
        self._key2ids = {}
        self._observer = _Observer()
        self.sut = _SUT()
        self.dataset = _Dataset()
        type(self).instances.append(self)

    def ingest(self, seeds):
        self.calls["ingest"] += 1
        self._key2ids = {"seed-1": ["unit-1"]}

    def persisted_units(self, scope):
        return [{"id": "unit-1", "content": "memory"}]

    def hydrate_key2ids(self, payload):
        self._key2ids = dict(payload["key2ids"])

    def prepare_seed_provenance(self, seeds):
        return None

    def run_query(self, case):
        self.calls["search"] += 1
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


class _FailingHarness(_Harness):
    def run_query(self, case):
        self.calls["search"] += 1
        raise RuntimeError("retrieve failed")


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


class SamplePipelineResumeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.run_store = RunStore(root / "run.sqlite3")
        self.artifacts = ArtifactStore(root / "artifacts")
        self.env = patch.dict(
            os.environ,
            {
                "REDIS_URL": "redis://127.0.0.1:6379/1",
                "ES_URL": "http://127.0.0.1:9200",
                "ES_FULLTEXT_INDEX": "i2",
                "ES_FULLTEXT_INDEX_L0": "i0",
                "ES_FULLTEXT_INDEX_L1": "i1",
                "MEM2_MILVUS_URI": "http://127.0.0.1:19530",
                "MEM2_MILVUS_COLLECTION": "c2",
                "MEM2_MILVUS_COLLECTION_L0": "c0",
                "MEM2_MILVUS_COLLECTION_L1": "c1",
                "SUT_COMMIT": "b" * 40,
            },
            clear=False,
        )
        self.env.start()
        _Harness.instances.clear()

    def tearDown(self):
        self.env.stop()
        self.temporary.cleanup()

    def pipeline(self):
        return SamplePipeline(
            dataset=_Dataset(),
            sample_id=1,
            sample_attempt=1,
            run_id="run-1",
            run_attempt_id="1",
            method_fingerprint="a" * 64,
            deployment_id="deploy",
            run_store=self.run_store,
            artifact_store=self.artifacts,
            judge=_Judge(),
            owner_id="worker-1",
            backend_factory=_backend_factory,
            manifest_path=Path(self.temporary.name) / "memory_store_manifest.json",
        )

    def test_resume_does_not_repeat_sut_calls(self):
        with patch("template.evaluation.control.sample_pipeline.EvalHarness", _Harness):
            first = self.pipeline().run()
            second = self.pipeline().run()
        self.assertEqual(len(first.run_result.per_case), 1)
        self.assertEqual(
            [instance.calls for instance in _Harness.instances],
            [
                {"ingest": 1, "search": 1, "artifacts": 1},
                {"ingest": 0, "search": 0, "artifacts": 1},
            ],
        )
        self.assertEqual(len(first.qa_records), 1)
        self.assertEqual(
            set(first.qa_records[0]["cutoffs"]),
            {"10", "20"},
        )
        self.assertEqual(first.qa_records[0]["answer_cutoff"], 10)
        self.assertEqual(second.qa_records, first.qa_records)
        self.assertEqual(
            [task.status for task in self.run_store.list_tasks("run-1")],
            ["pending_verification"],
        )
        accept_completed_sample(
            self.run_store,
            self.artifacts,
            "run-1",
            1,
            1,
            Path(self.temporary.name) / "sample-output",
        )
        self.assertEqual(self.run_store.list_tasks("run-1")[0].status, "succeeded")

    def test_failed_attempt_seals_allocated_store(self):
        manifest_path = Path(self.temporary.name) / "memory_store_manifest.json"
        run_store = self.run_store

        class _AssertingHarness(_FailingHarness):
            def ingest(self, seeds):
                self.allocation_count = len(
                    run_store.list_events("run-1", "memory_store.allocated")
                )
                super().ingest(seeds)

        pipeline = SamplePipeline(
            dataset=_Dataset(),
            sample_id=1,
            sample_attempt=1,
            run_id="run-1",
            run_attempt_id="1",
            method_fingerprint="a" * 64,
            deployment_id="deploy",
            run_store=self.run_store,
            artifact_store=self.artifacts,
            judge=_Judge(),
            owner_id="worker-1",
            backend_factory=_backend_factory,
            manifest_path=manifest_path,
        )
        with patch(
            "template.evaluation.control.sample_pipeline.EvalHarness",
            _AssertingHarness,
        ), self.assertRaisesRegex(RuntimeError, "retrieve failed"):
            pipeline.run()

        self.assertEqual(_Harness.instances[-1].allocation_count, 1)

        allocation_events = self.run_store.list_events(
            "run-1", "memory_store.allocated"
        )
        self.assertEqual(len(allocation_events), 1)
        allocation = allocation_events[0].payload["allocation"]
        sealed_events = self.run_store.list_events("run-1", "memory_store.sealed")
        self.assertEqual(len(sealed_events), 1)
        self.assertEqual(
            sealed_events[0].payload["memory_store_id"],
            allocation["memory_store_id"],
        )
        self.assertTrue(manifest_path.is_file())
        self.assertEqual(self.run_store.list_tasks("run-1")[0].status, "failed")


if __name__ == "__main__":
    unittest.main()
