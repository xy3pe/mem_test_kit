"""Unit tests for ResponseCacheStore resilience, user_version migrations, and cache keys."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from mem_eval_gateway.cache import (
    CACHE_DB_SCHEMA_VERSION,
    CacheRequestIdentity,
    CacheStoreOptions,
    CacheWriteMetadata,
    ResponseCacheStore,
    prepare_cache_request,
)


def _make_identity(
    user_content: str,
    *,
    logical_model_id: str = "DeepSeek-V4.1-Flash-1017",
) -> CacheRequestIdentity:
    payload = {
        "model": "DeepSeek-V4.1-Flash-1017",
        "temperature": 0.0,
        "messages": [{"role": "user", "content": user_content}],
    }
    return prepare_cache_request(
        "exact-chat-v1",
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        logical_model_id=logical_model_id,
    )


def _sample_body(text: str = "ok") -> bytes:
    return json.dumps(
        {
            "id": "chatcmpl-1",
            "choices": [
                {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        },
        separators=(",", ":"),
    ).encode("utf-8")


class ResponseCacheResilienceTests(unittest.TestCase):
    def test_put_sync_is_immediately_visible_and_preserves_first_writer_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path)
            try:
                self.assertEqual(store.busy_timeout_seconds, 30.0)
                ident = _make_identity("hello sync")
                self.assertTrue(store.put_sync(ident, _sample_body("first")))
                hit = store.lookup(ident.cache_key)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(json.loads(hit.body)["choices"][0]["message"]["content"], "first")

                self.assertTrue(store.put_sync(ident, _sample_body("second")))
                hit2 = store.lookup(ident.cache_key)
                self.assertIsNotNone(hit2)
                assert hit2 is not None
                self.assertEqual(json.loads(hit2.body)["choices"][0]["message"]["content"], "first")
            finally:
                store.close()

            conn = sqlite3.connect(str(db_path))
            try:
                journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(journal, "wal")
                self.assertEqual(user_version, CACHE_DB_SCHEMA_VERSION)
            finally:
                conn.close()

    def test_lookup_self_heals_corrupt_compressed_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path)
            try:
                ident = _make_identity("corrupt row")
                self.assertTrue(store.put_sync(ident, _sample_body("valid")))
                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    "UPDATE llm_responses SET response_blob = ? WHERE cache_key = ?",
                    (b"not-valid-zlib-bytes", ident.cache_key),
                )
                conn.commit()
                conn.close()

                self.assertIsNone(store.lookup(ident.cache_key))
                conn2 = sqlite3.connect(str(db_path))
                count = conn2.execute(
                    "SELECT COUNT(*) FROM llm_responses WHERE cache_key = ?",
                    (ident.cache_key,),
                ).fetchone()[0]
                conn2.close()
                self.assertEqual(count, 0)

                self.assertTrue(store.put_sync(ident, _sample_body("healed")))
                healed = store.lookup(ident.cache_key)
                self.assertIsNotNone(healed)
                assert healed is not None
                self.assertEqual(
                    json.loads(healed.body)["choices"][0]["message"]["content"],
                    "healed",
                )
            finally:
                store.close()

    def test_writer_loop_drains_batch_with_stop_sentinel_and_close_never_deadlocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path)
            idents = [_make_identity(f"msg-{i}") for i in range(12)]
            for idx, ident in enumerate(idents):
                self.assertTrue(store.enqueue(ident, _sample_body(f"ans-{idx}")))
            store.close()
            store.close()

            reader = ResponseCacheStore(db_path)
            try:
                for idx, ident in enumerate(idents):
                    hit = reader.lookup(ident.cache_key)
                    self.assertIsNotNone(hit, f"Missing queued item {idx}")
                    assert hit is not None
                    self.assertEqual(
                        json.loads(hit.body)["choices"][0]["message"]["content"],
                        f"ans-{idx}",
                    )
            finally:
                reader.close()

    def test_put_sync_retries_transient_sqlite_busy_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path)
            try:
                ident = _make_identity("busy retry")
                real_open = store._open_connection  # pylint: disable=protected-access
                attempts = {"n": 0}

                def flaky_open(*, read_only: bool = False):
                    if not read_only:
                        attempts["n"] += 1
                        if attempts["n"] <= 2:
                            raise sqlite3.OperationalError("database is locked")
                    return real_open(read_only=read_only)

                with mock.patch.object(store, "_open_connection", side_effect=flaky_open):
                    ok = store.put_sync(ident, _sample_body("after-retry"))
                self.assertTrue(ok)
                self.assertGreaterEqual(attempts["n"], 3)
                hit = store.lookup(ident.cache_key)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(
                    json.loads(hit.body)["choices"][0]["message"]["content"],
                    "after-retry",
                )
            finally:
                store.close()

    def test_lookup_never_deletes_on_source_count_mismatch_codec_mismatch_or_readonly(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path, options=CacheStoreOptions(start_writer=False))
            try:
                self.assertIsNone(store._writer_thread)  # pylint: disable=protected-access
                ident = _make_identity("mismatch check")
                self.assertTrue(store.put_sync(ident, _sample_body("valid")))

                self.assertIsNone(store.lookup(ident.cache_key, expected_source_count=99))
                self.assertIsNotNone(store.lookup(ident.cache_key, expected_source_count=0))

                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    "UPDATE llm_responses SET response_codec = 'zstd-v2' WHERE cache_key = ?",
                    (ident.cache_key,),
                )
                conn.commit()
                conn.close()
                self.assertIsNone(store.lookup(ident.cache_key))
                conn2 = sqlite3.connect(str(db_path))
                count = conn2.execute(
                    "SELECT COUNT(*) FROM llm_responses WHERE cache_key = ?",
                    (ident.cache_key,),
                ).fetchone()[0]
                conn2.close()
                self.assertEqual(count, 1)

                conn3 = sqlite3.connect(str(db_path))
                conn3.execute(
                    "UPDATE llm_responses SET response_codec = 'zlib-v1', response_blob = ? "
                    "WHERE cache_key = ?",
                    (b"bad-zlib", ident.cache_key),
                )
                conn3.commit()
                conn3.close()
                self.assertIsNone(store.lookup(ident.cache_key, allow_self_heal=False))
                conn4 = sqlite3.connect(str(db_path))
                count2 = conn4.execute(
                    "SELECT COUNT(*) FROM llm_responses WHERE cache_key = ?",
                    (ident.cache_key,),
                ).fetchone()[0]
                conn4.close()
                self.assertEqual(count2, 1)
            finally:
                store.close()

    def test_readonly_store_never_creates_missing_db_or_modifies_0444_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_db = Path(tmp) / "nonexistent" / "llm-responses.sqlite3"
            ro_missing = ResponseCacheStore(missing_db, options=CacheStoreOptions(read_only=True))
            try:
                ident = _make_identity("ro missing")
                self.assertIsNone(ro_missing.lookup(ident.cache_key))
                self.assertFalse(ro_missing.put_sync(ident, _sample_body("nope")))
                self.assertFalse(ro_missing.enqueue(ident, _sample_body("nope")))
                self.assertFalse(missing_db.exists())
                self.assertFalse(missing_db.parent.exists())
            finally:
                ro_missing.close()

            db_path = Path(tmp) / "ro.sqlite3"
            ident = _make_identity("ro existing")
            rw = ResponseCacheStore(db_path, options=CacheStoreOptions(start_writer=False))
            self.assertTrue(rw.put_sync(ident, _sample_body("seeded")))
            rw.close()
            db_path.chmod(0o444)
            try:
                ro = ResponseCacheStore(db_path, options=CacheStoreOptions(read_only=True))
                try:
                    hit = ro.lookup(ident.cache_key)
                    self.assertIsNotNone(hit)
                    self.assertFalse(ro.evict_corrupt_row(ident.cache_key))
                    self.assertFalse(ro.put_sync(ident, _sample_body("denied")))
                finally:
                    ro.close()
                self.assertEqual(db_path.stat().st_mode & 0o777, 0o444)
            finally:
                db_path.chmod(0o600)

    def test_schema_v1_migrates_in_place_to_v3_and_stores_url_only_in_provenance(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v1.sqlite3"
            legacy_ident = _make_identity("legacy v1 row")
            legacy_body = _sample_body("legacy answer")
            legacy_blob = zlib.compress(legacy_body, level=3)
            legacy_sha = hashlib.sha256(legacy_body).digest()

            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                PRAGMA user_version = 1;
                CREATE TABLE llm_responses (
                  cache_key BLOB PRIMARY KEY,
                  schema_version INTEGER NOT NULL,
                  profile_id TEXT NOT NULL,
                  system_context_sha256 BLOB NOT NULL,
                  user_input_sha256 BLOB NOT NULL,
                  request_semantics_sha256 BLOB NOT NULL,
                  response_codec TEXT NOT NULL,
                  response_blob BLOB NOT NULL,
                  response_sha256 BLOB NOT NULL,
                  raw_size INTEGER NOT NULL,
                  source_count INTEGER NOT NULL,
                  created_at INTEGER NOT NULL
                ) WITHOUT ROWID;
                """
            )
            conn.execute(
                "INSERT INTO llm_responses VALUES "
                "(?, 1, ?, ?, ?, ?, 'zlib-v1', ?, ?, ?, 0, 1700000000)",
                (
                    legacy_ident.cache_key,
                    legacy_ident.profile.profile_id,
                    legacy_ident.system_context_sha256,
                    legacy_ident.user_input_sha256,
                    legacy_ident.request_semantics_sha256,
                    legacy_blob,
                    legacy_sha,
                    len(legacy_body),
                ),
            )
            conn.commit()
            conn.close()

            ro = ResponseCacheStore(db_path, options=CacheStoreOptions(read_only=True))
            try:
                hit = ro.lookup(legacy_ident.cache_key)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit.body, legacy_body)
                self.assertEqual(hit.created_at, 1700000000)
                self.assertEqual(hit.upstream_id, "")
                self.assertEqual(hit.provider_model, "")
                self.assertEqual(hit.upstream_url, "")
                self.assertIsNone(hit.orig_upstream_elapsed_ms)
            finally:
                ro.close()

            rw = ResponseCacheStore(db_path, options=CacheStoreOptions(start_writer=False))
            try:
                migrated_hit = rw.lookup(legacy_ident.cache_key)
                self.assertIsNotNone(migrated_hit)
                assert migrated_hit is not None
                self.assertEqual(migrated_hit.body, legacy_body)

                self.assertTrue(
                    rw.put_sync(
                        legacy_ident,
                        _sample_body("ignored update"),
                        metadata=CacheWriteMetadata(
                            replace=False,
                            upstream_id="up-1",
                            provider_model="m-1",
                            upstream_url="http://127.0.0.1:9000/v1/chat/completions",
                            orig_upstream_elapsed_ms=123.5,
                        ),
                    )
                )
                still_legacy = rw.lookup(legacy_ident.cache_key)
                assert still_legacy is not None
                self.assertEqual(still_legacy.body, legacy_body)

                refreshed_body = _sample_body("refreshed clean answer")
                self.assertTrue(
                    rw.put_sync(
                        legacy_ident,
                        refreshed_body,
                        metadata=CacheWriteMetadata(
                            replace=True,
                            upstream_id="primary-up",
                            provider_model="DeepSeek-V4.1-Flash-1017",
                            upstream_url="https://relay.example.com/v1/chat/completions",
                            orig_upstream_elapsed_ms=456.25,
                        ),
                    )
                )
                refreshed_hit = rw.lookup(legacy_ident.cache_key)
                assert refreshed_hit is not None
                self.assertEqual(refreshed_hit.body, refreshed_body)
                self.assertEqual(refreshed_hit.upstream_id, "primary-up")
                self.assertEqual(refreshed_hit.provider_model, "DeepSeek-V4.1-Flash-1017")
                self.assertEqual(
                    refreshed_hit.upstream_url,
                    "https://relay.example.com/v1/chat/completions",
                )
                self.assertEqual(refreshed_hit.logical_model_id, "DeepSeek-V4.1-Flash-1017")
                assert refreshed_hit.orig_upstream_elapsed_ms is not None
                self.assertAlmostEqual(refreshed_hit.orig_upstream_elapsed_ms, 456.25)
                snap = rw.metrics.snapshot(pending_writes=0, mode="read-write")
                self.assertEqual(snap["write_existing"], 1)
                self.assertEqual(snap["write_replaced"], 1)
                self.assertTrue(snap["balanced"])
            finally:
                rw.close()

            verify = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(
                    verify.execute("PRAGMA user_version").fetchone()[0],
                    CACHE_DB_SCHEMA_VERSION,
                )
            finally:
                verify.close()

    def test_schema_v2_migrates_in_place_to_v3_and_preserves_existing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v2.sqlite3"
            ident = _make_identity("v2 row")
            body_bytes = _sample_body("v2 answer")
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                PRAGMA user_version = 2;
                CREATE TABLE llm_responses (
                  cache_key BLOB PRIMARY KEY,
                  schema_version INTEGER NOT NULL,
                  profile_id TEXT NOT NULL,
                  system_context_sha256 BLOB NOT NULL,
                  user_input_sha256 BLOB NOT NULL,
                  request_semantics_sha256 BLOB NOT NULL,
                  response_codec TEXT NOT NULL,
                  response_blob BLOB NOT NULL,
                  response_sha256 BLOB NOT NULL,
                  raw_size INTEGER NOT NULL,
                  source_count INTEGER NOT NULL,
                  created_at INTEGER NOT NULL,
                  upstream_id TEXT NOT NULL DEFAULT '',
                  provider_model TEXT NOT NULL DEFAULT '',
                  orig_upstream_elapsed_ms REAL
                ) WITHOUT ROWID;
                """
            )
            conn.execute(
                "INSERT INTO llm_responses VALUES "
                "(?, 2, ?, ?, ?, ?, 'zlib-v1', ?, ?, ?, 0, 1700000001, 'up-v2', 'model-v2', 42.0)",
                (
                    ident.cache_key,
                    ident.profile.profile_id,
                    ident.system_context_sha256,
                    ident.user_input_sha256,
                    ident.request_semantics_sha256,
                    zlib.compress(body_bytes, level=3),
                    hashlib.sha256(body_bytes).digest(),
                    len(body_bytes),
                ),
            )
            conn.commit()
            conn.close()

            store = ResponseCacheStore(db_path, options=CacheStoreOptions(start_writer=False))
            try:
                hit = store.lookup(ident.cache_key)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit.body, body_bytes)
                self.assertEqual(hit.upstream_id, "up-v2")
                self.assertEqual(hit.provider_model, "model-v2")
                self.assertEqual(hit.upstream_url, "")
            finally:
                store.close()

            verify = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(
                    verify.execute("PRAGMA user_version").fetchone()[0],
                    CACHE_DB_SCHEMA_VERSION,
                )
                cols = {
                    row[1] for row in verify.execute("PRAGMA table_info(llm_responses)").fetchall()
                }
                self.assertIn("upstream_url", cols)
                self.assertIn("logical_model_id", cols)
            finally:
                verify.close()

    def test_schema_v1_with_user_version_zero_migrates_in_place_to_v3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for initial_version in (0, CACHE_DB_SCHEMA_VERSION):
                db_path = Path(tmp) / f"v1-ver-{initial_version}.sqlite3"
                legacy_ident = _make_identity(f"legacy v1 ver={initial_version}")
                legacy_body = _sample_body(f"legacy answer {initial_version}")
                conn = sqlite3.connect(str(db_path))
                conn.executescript(
                    f"""
                    PRAGMA user_version = {initial_version};
                    CREATE TABLE llm_responses (
                      cache_key BLOB PRIMARY KEY,
                      schema_version INTEGER NOT NULL,
                      profile_id TEXT NOT NULL,
                      system_context_sha256 BLOB NOT NULL,
                      user_input_sha256 BLOB NOT NULL,
                      request_semantics_sha256 BLOB NOT NULL,
                      response_codec TEXT NOT NULL,
                      response_blob BLOB NOT NULL,
                      response_sha256 BLOB NOT NULL,
                      raw_size INTEGER NOT NULL,
                      source_count INTEGER NOT NULL,
                      created_at INTEGER NOT NULL
                    ) WITHOUT ROWID;
                    """
                )
                conn.execute(
                    "INSERT INTO llm_responses VALUES "
                    "(?, 1, ?, ?, ?, ?, 'zlib-v1', ?, ?, ?, 0, 1700000000)",
                    (
                        legacy_ident.cache_key,
                        legacy_ident.profile.profile_id,
                        legacy_ident.system_context_sha256,
                        legacy_ident.user_input_sha256,
                        legacy_ident.request_semantics_sha256,
                        zlib.compress(legacy_body, level=3),
                        hashlib.sha256(legacy_body).digest(),
                        len(legacy_body),
                    ),
                )
                conn.commit()
                conn.close()

                store = ResponseCacheStore(db_path, options=CacheStoreOptions(start_writer=False))
                try:
                    pre_hit = store.lookup(legacy_ident.cache_key)
                    self.assertIsNotNone(pre_hit)
                    assert pre_hit is not None
                    self.assertEqual(pre_hit.body, legacy_body)
                    self.assertEqual(pre_hit.upstream_url, "")
                    self.assertEqual(pre_hit.logical_model_id, "")

                    new_ident = _make_identity(f"new row ver={initial_version}")
                    new_body = _sample_body(f"new answer {initial_version}")
                    self.assertTrue(
                        store.put_sync(
                            new_ident,
                            new_body,
                            metadata=CacheWriteMetadata(
                                upstream_id="up-migrated",
                                provider_model="DeepSeek-V4.1-Flash-1017",
                                upstream_url="https://api.example.invalid/v1/chat/completions",
                                orig_upstream_elapsed_ms=88.5,
                            ),
                        )
                    )
                    new_hit = store.lookup(new_ident.cache_key)
                    self.assertIsNotNone(new_hit)
                    assert new_hit is not None
                    self.assertEqual(new_hit.body, new_body)
                    self.assertEqual(
                        new_hit.upstream_url, "https://api.example.invalid/v1/chat/completions"
                    )
                    self.assertEqual(new_hit.logical_model_id, "DeepSeek-V4.1-Flash-1017")
                finally:
                    store.close()

                verify = sqlite3.connect(str(db_path))
                try:
                    self.assertEqual(
                        verify.execute("PRAGMA user_version").fetchone()[0],
                        CACHE_DB_SCHEMA_VERSION,
                    )
                    cols = {
                        row[1]
                        for row in verify.execute("PRAGMA table_info(llm_responses)").fetchall()
                    }
                    self.assertIn("upstream_url", cols)
                    self.assertIn("logical_model_id", cols)
                    self.assertIn("upstream_id", cols)
                finally:
                    verify.close()


if __name__ == "__main__":
    unittest.main()
