import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from template.evaluation.contracts.memory_store import (
    ElasticsearchMemoryLocator,
    MemoryStoreAllocation,
    MilvusMemoryLocator,
    RedisMemoryLocator,
    ScopeIdentity,
    make_memory_store_id,
)
from template.evaluation.control.memory_store_lifecycle import (
    MemoryStoreLifecycle,
    MemoryStoreLifecycleError,
    apply_allocation_to_environment,
)
from template.evaluation.storage.artifact_store import ArtifactStore
from template.evaluation.storage.run_store import RunStore


class _Redis:
    def __init__(self, prefix, fail=False):
        self.keys = [f"{prefix}1", f"{prefix}2", "sibling:1"]
        self.fail = fail
        self.deleted = []

    def scan_iter(self, match, count):
        self.pattern = match
        return iter([key for key in self.keys if key.startswith(match.rstrip("*"))])

    def memory_usage(self, key):
        return 10

    def delete(self, *keys):
        if self.fail:
            raise RuntimeError("redis unavailable")
        self.deleted.extend(keys)
        return len(keys)


class _Indices:
    def __init__(self):
        self.deleted = []

    def stats(self, index):
        self.last_stats_index = index
        return {"_all": {"total": {"docs": {"count": 4}, "store": {"size_in_bytes": 20}}}}

    def delete(self, index, ignore):
        self.deleted.append((index, ignore))
        return {"acknowledged": True}


class _Elasticsearch:
    def __init__(self):
        self.indices = _Indices()


class _Milvus:
    def __init__(self):
        self.collections = {"c0", "c1", "c2"}
        self.dropped = []

    def get_collection_stats(self, collection_name):
        return {"row_count": 2}

    def has_collection(self, name):
        return name in self.collections

    def drop_collection(self, name):
        self.collections.remove(name)
        self.dropped.append(name)


def allocation(run_id="run-1", sample_id=7, sample_attempt=1):
    scope = ScopeIdentity("org", "", "user-1", "", "")
    return MemoryStoreAllocation(
        schema_version=1,
        memory_store_id=make_memory_store_id(
            run_id, sample_id, sample_attempt, "sample"
        ),
        run_id=run_id,
        sample_id=sample_id,
        sample_attempt=sample_attempt,
        purpose="sample",
        method_fingerprint="a" * 64,
        created_at="2026-10-26T00:00:00+00:00",
        scope=scope,
        redis=RedisMemoryLocator("redis://127.0.0.1:6379", 2, scope.redis_prefix),
        elasticsearch=ElasticsearchMemoryLocator(
            "http://127.0.0.1:9200", ("i0", "i1", "i2")
        ),
        milvus=MilvusMemoryLocator("http://127.0.0.1:19530", ("c0", "c1", "c2")),
    )


class MemoryStoreLifecycleTests(unittest.TestCase):
    def test_allocation_environment_uses_manifest_database_once(self):
        allocation = replace(
            self.allocation,
            redis=RedisMemoryLocator(
                "redis://127.0.0.1:6379/8",
                2,
                self.allocation.scope.redis_prefix,
            ),
        )

        with patch.dict(os.environ, {}, clear=False):
            apply_allocation_to_environment(allocation)
            self.assertEqual(
                os.environ["REDIS_URL"], "redis://127.0.0.1:6379/2"
            )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.run_store = RunStore(root / "run.sqlite3")
        self.run_store.register_run("run-1", "a" * 64, "deploy", "1")
        self.artifacts = ArtifactStore(root / "artifacts")
        self.lifecycle = MemoryStoreLifecycle(self.run_store, self.artifacts)
        self.allocation = allocation()
        self.lifecycle.ensure_allocation(self.allocation)
        self.redis = _Redis(self.allocation.redis.scope_prefix)
        self.es = _Elasticsearch()
        self.milvus = _Milvus()
        self.manifest = self.lifecycle.seal(
            self.allocation,
            sut_commit="b" * 40,
            adapter_contract_version="1",
            unit_ids=("u1", "u2"),
            unit_contents=("one", "two"),
            index_manifest={"indexes": ["i0", "i1", "i2"]},
            publish_path=root / "attempt" / "memory_store_manifest.json",
            redis_client=self.redis,
            elasticsearch_client=self.es,
            milvus_client=self.milvus,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_existing_allocation_is_reused_when_only_created_at_differs(self):
        retry_allocation = replace(
            self.allocation,
            created_at="2026-10-27T00:00:00+00:00",
        )
        existing = self.lifecycle.ensure_allocation(retry_allocation)
        self.assertEqual(existing.created_at, self.allocation.created_at)
        self.assertEqual(existing.memory_store_id, self.allocation.memory_store_id)

    def test_manifest_is_measured_and_published(self):
        self.assertEqual(self.manifest.actual_unit_count, 2)
        self.assertEqual(self.manifest.measurements.elasticsearch.object_count, 4)
        self.assertEqual(len(self.lifecycle.list_allocations("run-1")), 1)

    def test_active_run_cannot_delete_store(self):
        with self.assertRaises(MemoryStoreLifecycleError):
            self.lifecycle.delete(
                self.allocation,
                redis_client=self.redis,
                elasticsearch_client=self.es,
                milvus_client=self.milvus,
            )

    def test_failed_attempt_can_be_deleted_while_owner_run_is_active(self):
        result = self.lifecycle.delete_failed_attempt(
            self.allocation,
            redis_client=self.redis,
            elasticsearch_client=self.es,
            milvus_client=self.milvus,
            outcome_status="failed",
            failure_class="BackendError",
        )

        self.assertTrue(result["ok"])
        self.assertEqual(
            self.run_store.active_memory_store_references(
                self.allocation.memory_store_id
            ),
            (),
        )
        intent = next(
            event
            for event in self.run_store.list_events(
                "run-1", "memory_store.delete_intent"
            )
            if event.payload["memory_store_id"]
            == self.allocation.memory_store_id
        )
        self.assertEqual(intent.payload["reason"], "attempt_failed")
        self.assertEqual(intent.payload["failure_class"], "BackendError")

    def test_failed_attempt_delete_rejects_other_active_reference(self):
        self.run_store.add_memory_store_reference(
            self.allocation.memory_store_id,
            "run-1",
            "unexpected-consumer",
            active=True,
        )
        with self.assertRaisesRegex(
            MemoryStoreLifecycleError, "unexpected-consumer"
        ):
            self.lifecycle.delete_failed_attempt(
                self.allocation,
                redis_client=self.redis,
                elasticsearch_client=self.es,
                milvus_client=self.milvus,
                outcome_status="failed",
                failure_class="BackendError",
            )

    def test_failed_attempt_delete_rejects_active_store_lease(self):
        self.run_store.acquire_lease(
            f"memory_store:{self.allocation.memory_store_id}",
            "consumer",
            60,
        )
        with self.assertRaisesRegex(MemoryStoreLifecycleError, "lease"):
            self.lifecycle.delete_failed_attempt(
                self.allocation,
                redis_client=self.redis,
                elasticsearch_client=self.es,
                milvus_client=self.milvus,
                outcome_status="blocked",
                failure_class="content_policy",
            )

    def test_failed_attempt_partial_backend_failure_is_audited(self):
        self.redis.fail = True

        result = self.lifecycle.delete_failed_attempt(
            self.allocation,
            redis_client=self.redis,
            elasticsearch_client=self.es,
            milvus_client=self.milvus,
            outcome_status="failed",
            failure_class="BackendError",
        )

        self.assertFalse(result["ok"])
        self.assertFalse(result["backends"]["redis"]["ok"])
        failed = next(
            event
            for event in self.run_store.list_events(
                "run-1", "memory_store.delete_failed"
            )
            if event.payload["memory_store_id"]
            == self.allocation.memory_store_id
        )
        self.assertEqual(failed.payload["reason"], "attempt_failed")

    def test_cleanup_failed_attempt_continues_after_backend_open_error(self):
        calls = []

        @contextmanager
        def factory(allocation):
            calls.append(allocation.memory_store_id)
            raise RuntimeError("backend unavailable")
            yield

        results = self.lifecycle.cleanup_failed_attempt(
            run_id="run-1",
            sample_id=self.allocation.sample_id,
            sample_attempt=self.allocation.sample_attempt,
            outcome_status="failed",
            failure_class="BackendError",
            backend_factory=factory,
        )

        self.assertEqual(calls, [self.allocation.memory_store_id])
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["ok"])
        failed = next(
            event
            for event in self.run_store.list_events(
                "run-1", "memory_store.delete_failed"
            )
            if event.payload["memory_store_id"]
            == self.allocation.memory_store_id
        )
        self.assertEqual(failed.payload["error_type"], "RuntimeError")

    def test_completed_run_delete_is_scoped_and_audited(self):
        self.run_store.set_run_status("run-1", "completed")
        result = self.lifecycle.delete(
            self.allocation,
            redis_client=self.redis,
            elasticsearch_client=self.es,
            milvus_client=self.milvus,
        )
        self.assertTrue(result["ok"])
        prefix = self.allocation.redis.scope_prefix
        self.assertEqual(self.redis.deleted, [f"{prefix}1", f"{prefix}2"])
        self.assertNotIn("c0", self.milvus.collections)
        event_types = [event.event_type for event in self.run_store.list_events("run-1")]
        self.assertIn("memory_store.delete_intent", event_types)
        self.assertIn("memory_store.deleted", event_types)

    def test_active_consumer_in_another_runstore_blocks_delete(self):
        self.run_store.set_run_status("run-1", "completed")
        other = RunStore(Path(self.temporary.name) / "other.sqlite3")
        other.register_run("run-2", "c" * 64, "deploy", "1")
        other.add_memory_store_reference(
            self.allocation.memory_store_id, "run-2", "readonly-reuse"
        )
        with self.assertRaises(MemoryStoreLifecycleError):
            self.lifecycle.delete(
                self.allocation,
                redis_client=self.redis,
                elasticsearch_client=self.es,
                milvus_client=self.milvus,
                consumer_stores=(other,),
            )

    def test_incomplete_allocation_can_be_deleted_without_manifest(self):
        incomplete = allocation(sample_id=8, sample_attempt=1)
        self.lifecycle.ensure_allocation(incomplete)
        self.run_store.set_run_status("run-1", "completed")
        redis = _Redis(incomplete.redis.scope_prefix)
        result = self.lifecycle.delete(
            incomplete,
            redis_client=redis,
            elasticsearch_client=self.es,
            milvus_client=self.milvus,
        )
        self.assertTrue(result["ok"])
        events = self.run_store.list_events("run-1")
        intent = next(
            event for event in events if event.event_type == "memory_store.delete_intent"
        )
        self.assertEqual(intent.payload["memory_store_id"], incomplete.memory_store_id)
        self.assertIn("measurements", intent.payload)
        self.assertIn("duration_seconds", result["backends"]["redis"])

    def test_partial_failure_is_visible_and_non_success(self):
        self.run_store.set_run_status("run-1", "completed")
        self.redis.fail = True
        result = self.lifecycle.delete(
            self.allocation,
            redis_client=self.redis,
            elasticsearch_client=self.es,
            milvus_client=self.milvus,
        )
        self.assertFalse(result["ok"])
        self.assertFalse(result["backends"]["redis"]["ok"])
        event_types = [event.event_type for event in self.run_store.list_events("run-1")]
        self.assertIn("memory_store.delete_failed", event_types)


if __name__ == "__main__":
    unittest.main()
