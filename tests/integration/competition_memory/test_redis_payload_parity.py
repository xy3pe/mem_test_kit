from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from jiuwen_memory.common.type_def import Scope

from infra.competition_redis_index.prefix_index import (
    _payload_snapshot,
    backfill,
    ledger_audit,
    storage_audit,
    verify,
)
from infra.competition_redis_index.redis_kv import RedisKVStore


def _test_redis_url() -> str:
    import os
    from urllib.parse import urlparse

    url = os.environ.get("COMPETITION_TEST_REDIS_URL", "")
    if not url:
        raise unittest.SkipTest("COMPETITION_TEST_REDIS_URL is not set")
    host = urlparse(url).hostname or ""
    if host in {"aml-commercial-v1-redis-1", "aml-open-source-v1-redis-1", "redis"}:
        raise RuntimeError("refusing to run destructive tests against a competition Redis")
    if "aml-redis-index-test" not in host and host not in {"127.0.0.1", "localhost"}:
        raise RuntimeError(f"unexpected test Redis host: {host}")
    return url


class RedisPayloadParityIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = _test_redis_url()
        import redis

        cls.redis = redis.Redis.from_url(cls.url, decode_responses=False)
        cls.redis.ping()

    def setUp(self):
        self.redis.flushdb()
        self.scope = Scope(org="aml_user", user="parity-user")

    def test_backfill_changes_only_derived_indexes(self):
        key_a = RedisKVStore._namespaced(self.scope, "/memory/a")
        key_cn = RedisKVStore._namespaced(self.scope, "/memory/中文")
        self.redis.set(key_a, b"value-a")
        self.redis.set(key_cn, b"value-cn")
        self.redis.pexpire(key_cn, 3_600_000)

        before = _payload_snapshot(self.redis, batch_size=2)
        backfill(self.redis, batch_size=2)
        after = _payload_snapshot(self.redis, batch_size=2)
        self.assertEqual(before, after)

        verified = verify(self.redis, batch_size=2)
        self.assertTrue(verified["ok"])
        self.assertEqual(verified["payload_key_count"], 2)

        backfill(self.redis, batch_size=1)
        repeated = _payload_snapshot(self.redis, batch_size=2)
        self.assertEqual(before, repeated)

        state = json.loads(self.redis.get("!aml-kv-index-state-v1"))
        self.assertEqual(
            state,
            {"payload_key_count": 2, "state": "complete", "version": "1"},
        )
        storage = storage_audit(self.redis, volume_path=None)
        self.assertEqual(storage["payload_key_count"], 2)
        self.assertGreater(storage["reserved_index_key_count"], 0)
        self.assertGreater(storage["dbsize"], storage["payload_key_count"])
        self.assertIn("used_memory", storage["memory"])

    def test_ledger_audit_is_read_only_and_deterministic(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "requests.sqlite3"
            db = sqlite3.connect(path)
            db.executescript(
                """
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE users (
                    user_id TEXT PRIMARY KEY, generation TEXT NOT NULL, dirty INTEGER NOT NULL);
                CREATE TABLE requests (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    digest TEXT NOT NULL, payload TEXT NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(user_id, request_id));
                INSERT INTO settings VALUES ('fingerprint', 'fingerprint-a');
                INSERT INTO users VALUES ('user-1', 'generation-1', 0);
                INSERT INTO requests(user_id, request_id, digest, payload, done)
                VALUES ('user-1', 'request-1', 'digest-1', '{"x":1}', 1);
                INSERT INTO requests(user_id, request_id, digest, payload, done)
                VALUES ('user-2', 'request-2', 'digest-2', '{"x":2}', 0);
                """
            )
            db.commit()
            db.close()

            first = ledger_audit(temp)
            second = ledger_audit(temp)
            self.assertEqual(first, second)
            self.assertEqual(first["fingerprint"], "fingerprint-a")
            self.assertEqual(first["users_count"], 1)
            self.assertEqual(first["requests_count"], 2)
            self.assertEqual(first["done_zero_count"], 1)
            self.assertFalse(Path(temp, "requests.sqlite3-wal").exists())


if __name__ == "__main__":
    unittest.main()
