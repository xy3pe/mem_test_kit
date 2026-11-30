import unittest

from template.evaluation.contracts.memory_store import (
    BackendMeasurement,
    ElasticsearchMemoryLocator,
    MemoryStoreAllocation,
    MemoryStoreMeasurements,
    MilvusMemoryLocator,
    RedisMemoryLocator,
    ScopeIdentity,
)
from template.evaluation.sut.memory_store_inventory import measure_memory_store


class _Redis:
    def scan_iter(self, match, count):
        return iter(["org:_:user:_:_:1", "org:_:user:_:_:2"])

    def memory_usage(self, key):
        return 12


class _Indices:
    def stats(self, index):
        return {"_all": {"total": {"docs": {"count": 3}, "store": {"size_in_bytes": 128}}}}


class _Elasticsearch:
    indices = _Indices()


class _Milvus:
    def get_collection_stats(self, collection_name):
        return {"row_count": 5}


class _NotFound(Exception):
    status_code = 404


class _PartialIndices:
    def stats(self, index):
        if isinstance(index, list):
            raise _NotFound("combined index stats are unavailable")
        if index == "i1":
            raise _NotFound("missing")
        return {"_all": {"total": {"docs": {"count": 2}, "store": {"size_in_bytes": 4}}}}


class _PartialElasticsearch:
    indices = _PartialIndices()


class _PartialMilvus:
    def get_collection_stats(self, collection_name):
        if collection_name == "c1":
            raise RuntimeError("collection not found")
        return {"row_count": 5}


class _Forbidden(Exception):
    status_code = 403


class _BrokenIndices:
    def stats(self, index):
        raise _Forbidden("forbidden")


class _BrokenElasticsearch:
    indices = _BrokenIndices()


class _BrokenMilvus:
    def get_collection_stats(self, collection_name):
        raise RuntimeError("connection refused")


def _allocation() -> MemoryStoreAllocation:
    scope = ScopeIdentity("org", "", "user", "", "")
    return MemoryStoreAllocation(
        schema_version=1,
        memory_store_id="a" * 64,
        run_id="run",
        sample_id=1,
        sample_attempt=1,
        purpose="sample",
        method_fingerprint="b" * 64,
        created_at="2026-10-26T00:00:00+00:00",
        scope=scope,
        redis=RedisMemoryLocator("redis://localhost:6379", 0, scope.redis_prefix),
        elasticsearch=ElasticsearchMemoryLocator(
            "http://localhost:9200", ("i0", "i1", "i2")
        ),
        milvus=MilvusMemoryLocator(
            "http://localhost:19530", ("c0", "c1", "c2")
        ),
    )


class MemoryStoreInventoryTests(unittest.TestCase):
    def test_three_backends_are_measured_without_estimating(self):
        allocation = _allocation()
        measurements = measure_memory_store(
            allocation,
            redis_client=_Redis(),
            elasticsearch_client=_Elasticsearch(),
            milvus_client=_Milvus(),
        )
        self.assertEqual(measurements.redis.object_count, 2)
        self.assertEqual(measurements.redis.storage_bytes, 24)
        self.assertEqual(measurements.elasticsearch.object_count, 3)
        self.assertEqual(measurements.elasticsearch.storage_bytes, 128)
        self.assertEqual(measurements.milvus.object_count, 15)
        self.assertIsNone(measurements.milvus.storage_bytes)

    def test_uncreated_optional_tier_resources_are_measured_as_absent(self):
        measurements = measure_memory_store(
            _allocation(),
            redis_client=_Redis(),
            elasticsearch_client=_PartialElasticsearch(),
            milvus_client=_PartialMilvus(),
        )

        self.assertEqual(measurements.elasticsearch.object_count, 4)
        self.assertEqual(measurements.elasticsearch.storage_bytes, 8)
        self.assertIn("missing=1", measurements.elasticsearch.source)
        self.assertEqual(measurements.milvus.object_count, 10)
        self.assertIn("missing=1", measurements.milvus.source)

    def test_backend_errors_other_than_absent_optional_resources_remain_errors(self):
        measurements = measure_memory_store(
            _allocation(),
            redis_client=_Redis(),
            elasticsearch_client=_BrokenElasticsearch(),
            milvus_client=_BrokenMilvus(),
        )

        self.assertEqual(measurements.elasticsearch.status.value, "error")
        self.assertEqual(measurements.milvus.status.value, "error")


if __name__ == "__main__":
    unittest.main()
