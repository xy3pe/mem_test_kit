import json
import unittest

from template.evaluation.contracts.memory_store import (
    BackendMeasurement,
    ElasticsearchMemoryLocator,
    MeasurementStatus,
    MemoryStoreAllocation,
    MemoryStoreManifest,
    MemoryStoreMeasurements,
    MemoryStoreStatus,
    MilvusMemoryLocator,
    RedisMemoryLocator,
    ScopeIdentity,
    manifest_to_mapping,
    sanitize_backend_url,
)
from template.evaluation.contracts.specs import canonical_sha256


def allocation() -> MemoryStoreAllocation:
    scope = ScopeIdentity("org", "", "question-1", "", "")
    return MemoryStoreAllocation(
        schema_version=1,
        memory_store_id="a" * 64,
        run_id="run-1",
        sample_id=1,
        sample_attempt=1,
        purpose="sample",
        method_fingerprint="b" * 64,
        created_at="2026-10-26T00:00:00+00:00",
        scope=scope,
        redis=RedisMemoryLocator(
            "redis://127.0.0.1:6379/0", 0, scope.redis_prefix
        ),
        elasticsearch=ElasticsearchMemoryLocator(
            "http://127.0.0.1:9200", ("i0", "i1", "i2")
        ),
        milvus=MilvusMemoryLocator(
            "http://127.0.0.1:19530", ("c0", "c1", "c2")
        ),
    )


def measurement(
    status=MeasurementStatus.MEASURED,
    *,
    object_count=1,
    storage_bytes=10,
    error="",
) -> BackendMeasurement:
    return BackendMeasurement(
        status=status,
        object_count=object_count,
        storage_bytes=storage_bytes,
        source="test",
        observed_at="2026-10-26T00:00:00+00:00",
        error=error,
    )


def manifest(redis_measurement=None) -> MemoryStoreManifest:
    return MemoryStoreManifest(
        schema_version=1,
        allocation=allocation(),
        sealed_at="2026-10-26T00:01:00+00:00",
        sut_commit="c" * 40,
        adapter_contract_version="1",
        expected_unit_ids=("u1",),
        expected_unit_count=1,
        content_sha256="d" * 64,
        index_manifest_sha256="e" * 64,
        actual_unit_count=1,
        measurements=MemoryStoreMeasurements(
            redis=redis_measurement or measurement(),
            elasticsearch=measurement(),
            milvus=measurement(),
        ),
    )


class MemoryStoreManifestTests(unittest.TestCase):
    def test_redis_connection_url_has_exactly_one_database_path(self):
        scope = ScopeIdentity("org", "", "question-1", "", "")
        locator = RedisMemoryLocator(
            "redis://127.0.0.1:6379/0?ssl=true",
            19,
            scope.redis_prefix,
        )

        self.assertEqual(
            locator.connection_url,
            "redis://127.0.0.1:6379/19?ssl=true",
        )

    def test_backend_identity_removes_credentials_and_secret_queries(self):
        identity = sanitize_backend_url(
            "redis://user:password@Redis.Example:6379/0"
            "?api_key=secret&ssl=true#fragment"
        )
        self.assertEqual(identity, "redis://redis.example:6379/0?ssl=true")

    def test_manifest_mapping_is_canonical_and_secret_free(self):
        value = manifest()
        first = manifest_to_mapping(value)
        second = manifest_to_mapping(value)
        self.assertEqual(canonical_sha256(first), canonical_sha256(second))
        encoded = json.dumps(first, sort_keys=True)
        self.assertNotIn("password", encoded.lower())
        self.assertNotIn("api_key", encoded.lower())
        self.assertNotIn("authorization", encoded.lower())

    def test_unmeasured_backend_is_incomplete_even_with_zero_actual_units(self):
        value = manifest(
            measurement(
                MeasurementStatus.UNSUPPORTED,
                object_count=None,
                storage_bytes=None,
                error="client unavailable",
            )
        )
        incomplete = MemoryStoreManifest(
            **{
                **value.__dict__,
                "actual_unit_count": 0,
            }
        )
        self.assertEqual(incomplete.status(), MemoryStoreStatus.INCOMPLETE)


if __name__ == "__main__":
    unittest.main()
