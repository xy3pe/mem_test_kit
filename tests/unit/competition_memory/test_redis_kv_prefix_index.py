from __future__ import annotations

import json
import unittest

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.type_def import Scope

from infra.competition_redis_index.redis_kv import (
    INDEX_KEY_PREFIX,
    INDEX_STATE_KEY,
    SCOPE_REGISTRY_KEY,
    RedisKVStore,
    canonical_index_state,
    index_key_from_scope_json,
    index_state_key,
    is_reserved_index_key,
    parse_index_state,
    scope_index_key,
    scope_json_bytes,
    scope_registry_key,
)


class _EmptyRedis:
    def __init__(self):
        self.bounds = None

    def zrangebylex(self, _key, *, min, max):
        self.bounds = (min, max)
        return []


class ScopeIndexHelpersTest(unittest.TestCase):
    def test_scope_json_and_index_key_are_canonical(self):
        scope = Scope(
            org="aml_user",
            space="",
            user="中文-user",
            agent="",
            session="",
        )
        payload = scope_json_bytes(scope)
        self.assertEqual(
            payload,
            json.dumps(
                ["aml_user", "_", "中文-user", "_", "_"],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8"),
        )
        self.assertEqual(index_key_from_scope_json(payload), scope_index_key(scope))
        self.assertRegex(scope_index_key(scope), r"^!aml-kv-index-v1:[0-9a-f]{64}$")

    def test_reserved_keys_are_the_only_derived_namespaces(self):
        self.assertTrue(is_reserved_index_key(INDEX_STATE_KEY))
        self.assertTrue(is_reserved_index_key(SCOPE_REGISTRY_KEY))
        self.assertTrue(is_reserved_index_key(f"{INDEX_KEY_PREFIX}{'0' * 64}"))
        self.assertTrue(is_reserved_index_key(b"!aml-kv-scopes-v1"))
        self.assertFalse(is_reserved_index_key("aml_user:_:user:_:_:/memory/1"))
        self.assertEqual(index_state_key(), INDEX_STATE_KEY)
        self.assertEqual(scope_registry_key(), SCOPE_REGISTRY_KEY)

    def test_complete_state_is_strict(self):
        self.assertEqual(parse_index_state(canonical_index_state(12)).payload_key_count, 12)
        invalid = [
            None,
            b"not-json",
            b'{"payload_key_count":0,"state":"building","version":"1"}',
            b'{"payload_key_count":0,"state":"complete","version":"2"}',
            b'{"payload_key_count":true,"state":"complete","version":"1"}',
            b'{"payload_key_count":-1,"state":"complete","version":"1"}',
            b'{"payload_key_count":0,"state":"complete","version":"1","extra":1}',
        ]
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(BackendError):
                parse_index_state(raw)

    def test_unicode_prefix_is_passed_as_binary_bounds(self):
        store = RedisKVStore(url="redis://example/0")
        fake = _EmptyRedis()
        store._client = fake
        store._client_fingerprint = store._client_key()
        store._index_validated_fingerprint = store._client_fingerprint

        self.assertEqual(store.scan(Scope(org="aml", user="u"), "/记忆/"), [])
        self.assertEqual(fake.bounds, (b"[/\xe8\xae\xb0\xe5\xbf\x86/",
                                      b"[/\xe8\xae\xb0\xe5\xbf\x86/\xff"))


if __name__ == "__main__":
    unittest.main()
