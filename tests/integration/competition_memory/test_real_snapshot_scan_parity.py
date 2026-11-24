from __future__ import annotations

import os
import unittest
from collections import defaultdict
from urllib.parse import urlparse

from jiuwen_memory.common.type_def import Scope

from infra.competition_redis_index.prefix_index import parse_payload_key
from infra.competition_redis_index.redis_kv import (
    RedisKVStore,
    _scope_from_json,
    scope_json_bytes,
)


def _snapshot_url() -> str:
    url = os.environ.get("COMPETITION_SNAPSHOT_REDIS_URL", "")
    if not url:
        raise unittest.SkipTest("COMPETITION_SNAPSHOT_REDIS_URL is not set")
    host = urlparse(url).hostname or ""
    if host in {"aml-commercial-v1-redis-1", "aml-open-source-v1-redis-1", "redis"}:
        raise RuntimeError("refusing to audit a live competition Redis")
    if "aml-redis-snapshot" not in host:
        raise RuntimeError(f"unexpected snapshot Redis host: {host}")
    return url


class ProductionSnapshotScanParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = _snapshot_url()
        import redis

        cls.redis = redis.Redis.from_url(cls.url, decode_responses=False)
        cls.redis.ping()

    def test_indexed_scan_matches_legacy_keyspace_collection_semantics(self):
        expected: dict[bytes, set[str]] = defaultdict(set)
        scopes: dict[bytes, Scope] = {}
        prefixes: set[str] = set()
        key_count = 0
        for raw in self.redis.scan_iter(match="*", count=1000):
            parsed = parse_payload_key(raw)
            if parsed is None:
                continue
            scope, logical_key, _full_key = parsed
            scope_json = scope_json_bytes(scope)
            expected[scope_json].add(logical_key)
            scopes[scope_json] = scope
            key_count += 1
            if logical_key.startswith("/"):
                parts = logical_key.split("/")
                if len(parts) >= 3:
                    prefix = (
                        f"/schema/{parts[2]}/"
                        if parts[1] == "schema"
                        else f"/{parts[1]}/"
                    )
                    prefixes.add(prefix)

        self.assertGreater(key_count, 0)
        store = RedisKVStore(url=self.url)
        registered = {scope_json_bytes(scope) for scope in store.scopes()}
        self.assertEqual(registered, set(expected))

        self.redis.config_resetstat()
        for scope_json, expected_keys in expected.items():
            actual = store.scan(scopes[scope_json])
            self.assertEqual({key for key, _value in actual}, expected_keys)
            self.assertEqual(len(actual), len(expected_keys))
            if actual:
                key, value = actual[0]
                full_key = RedisKVStore._namespaced(scopes[scope_json], key)
                self.assertEqual(value, self.redis.get(full_key))

        sample_scopes = list(expected)[:: max(1, len(expected) // 20)][:20]
        for scope_json in sample_scopes:
            for prefix in prefixes:
                actual = store.scan(scopes[scope_json], prefix)
                expected_keys = {
                    key for key in expected[scope_json] if key.startswith(prefix)
                }
                self.assertEqual({key for key, _value in actual}, expected_keys)

        stats = self.redis.info("commandstats")
        self.assertNotIn("cmdstat_scan", stats)
        self.assertGreaterEqual(
            stats["cmdstat_zrangebylex"]["calls"], len(expected) + len(sample_scopes) * len(prefixes)
        )


if __name__ == "__main__":
    unittest.main()
