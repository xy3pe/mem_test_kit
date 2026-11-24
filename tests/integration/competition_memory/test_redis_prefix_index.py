from __future__ import annotations

import os
import time
import unittest
from urllib.parse import urlparse

from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError
from jiuwen_memory.common.type_def import Scope

from infra.competition_redis_index.prefix_index import backfill, verify
from infra.competition_redis_index.redis_kv import (
    RedisKVStore,
    canonical_index_state,
    index_state_key,
    scope_index_key,
    scope_json_bytes,
    scope_registry_key,
)


def _test_redis_url() -> str:
    url = os.environ.get("COMPETITION_TEST_REDIS_URL", "")
    if not url:
        raise unittest.SkipTest("COMPETITION_TEST_REDIS_URL is not set")
    host = urlparse(url).hostname or ""
    if host in {"aml-commercial-v1-redis-1", "aml-open-source-v1-redis-1", "redis"}:
        raise RuntimeError("refusing to run destructive tests against a competition Redis")
    if "aml-redis-index-test" not in host and host not in {"127.0.0.1", "localhost"}:
        raise RuntimeError(f"unexpected test Redis host: {host}")
    return url


class RedisPrefixIndexIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = _test_redis_url()
        import redis

        cls.redis = redis.Redis.from_url(cls.url, decode_responses=False)
        cls.redis.ping()

    def setUp(self):
        self.redis.flushdb()
        self.store = RedisKVStore(url=self.url)
        self.scope = Scope(org="aml_user", user="user-1")
        self.other = Scope(org="aml_user", user="user-2")

    def test_scan_fails_closed_until_backfill_completes(self):
        self.store.insert(self.scope, "/memory/one", b"one")
        with self.assertRaises(BackendError):
            self.store.scan(self.scope, "/memory/")

        result = backfill(self.redis, batch_size=100)
        self.assertTrue(result["ok"])
        self.assertEqual(
            self.store.scan(self.scope, "/memory/"),
            [("/memory/one", b"one")],
        )

    def test_verify_accepts_runtime_writes_after_backfill(self):
        backfill(self.redis, batch_size=100)
        self.store.insert(self.scope, "/memory/one", b"one")
        self.store.insert(self.other, "/memory/two", b"two")

        verified = verify(self.redis, batch_size=100)
        self.assertTrue(verified["ok"])
        self.assertEqual(verified["payload_key_count"], 2)
        self.assertEqual(verified["state_payload_key_count"], 0)

    def test_complete_state_without_registry_returns_empty(self):
        self.redis.set(index_state_key(), canonical_index_state(1))

        store = RedisKVStore(url=self.url)
        self.assertEqual(store.scan(self.scope, "/memory/"), [])

    def test_scopes_ignores_and_removes_stale_registry_member(self):
        backfill(self.redis, batch_size=100)
        raw_scope = scope_json_bytes(self.scope)
        self.redis.sadd(scope_registry_key(), raw_scope)

        self.assertEqual(self.store.scopes(), [])
        self.assertFalse(self.redis.sismember(scope_registry_key(), raw_scope))

    def test_crud_prefix_scope_isolation_and_delete_cleanup(self):
        backfill(self.redis, batch_size=100)
        self.store.insert(self.scope, "/memory/a", b"a")
        self.store.insert(self.scope, "/memory/中文", b"cn")
        self.store.insert(self.scope, "/schema/entities/e1", b"entity")
        self.store.insert(self.other, "/memory/a", b"other")

        self.assertEqual(
            self.store.scan(self.scope, "/memory/"),
            [("/memory/a", b"a"), ("/memory/中文", b"cn")],
        )
        self.assertEqual(self.store.scan(self.other, "/memory/"), [("/memory/a", b"other")])
        with self.assertRaises(ConflictError):
            self.store.insert(self.scope, "/memory/a", b"duplicate")

        self.store.update(self.scope, "/memory/a", b"updated")
        self.assertEqual(self.store.get(self.scope, "/memory/a"), b"updated")
        with self.assertRaises(NotFoundError):
            self.store.update(self.scope, "/memory/missing", b"missing")

        self.store.delete(self.scope, "/memory/a")
        self.store.delete(self.scope, "/memory/a")
        self.assertFalse(self.store.exists(self.scope, "/memory/a"))

        self.store.delete(self.scope, "/memory/中文")
        self.store.delete(self.scope, "/schema/entities/e1")
        self.assertEqual(
            self.store.scopes(),
            [self.other],
        )

    def test_scan_does_not_run_global_key_scan(self):
        backfill(self.redis, batch_size=100)
        self.store.insert(self.scope, "/memory/one", b"one")
        pipeline = self.redis.pipeline(transaction=False)
        for index in range(10_000):
            pipeline.set(f"unrelated:{index}", b"x")
        pipeline.execute()

        self.redis.config_resetstat()
        self.assertEqual(
            self.store.scan(self.scope, "/memory/"),
            [("/memory/one", b"one")],
        )
        stats = self.redis.info("commandstats")
        self.assertNotIn("cmdstat_scan", stats)
        self.assertGreater(stats["cmdstat_zrangebylex"]["calls"], 0)

    def test_expired_payload_is_hidden_and_stale_member_is_cleaned(self):
        backfill(self.redis, batch_size=100)
        self.store.insert(self.scope, "/memory/short", b"alive", ttl=1.0)
        self.assertEqual(self.store.scan(self.scope, "/memory/"),
                         [("/memory/short", b"alive")])
        time.sleep(1.2)
        self.assertEqual(self.store.scan(self.scope, "/memory/"), [])
        self.assertEqual(self.redis.zcard(scope_index_key(self.scope)), 0)
        self.assertEqual(self.redis.exists(scope_registry_key()), 0)

    def test_scopes_never_report_reserved_namespaces(self):
        backfill(self.redis, batch_size=100)
        self.store.insert(self.scope, "/memory/one", b"one")
        self.store.insert(self.other, "/memory/two", b"two")
        self.assertEqual(
            {(scope.org, scope.user) for scope in self.store.scopes()},
            {(self.scope.org, self.scope.user), (self.other.org, self.other.user)},
        )


if __name__ == "__main__":
    unittest.main()
