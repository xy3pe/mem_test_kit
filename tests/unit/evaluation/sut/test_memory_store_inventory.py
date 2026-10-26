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


class MemoryStoreInventoryTests(unittest.TestCase):
    def test_three_backends_are_measured_without_estimating(self):
        scope = ScopeIdentity("org", "", "user", "", "")
        allocation = MemoryStoreAllocation(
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


if __name__ == "__main__":
    unittest.main()
