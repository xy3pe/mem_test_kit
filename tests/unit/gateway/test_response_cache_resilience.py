"""Unit tests for Phase 46 ResponseCacheStore resilience (busy retries, put_sync, corrupt-row self-heal, writer shutdown)."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE_DIR = REPO_ROOT / "template"
if str(TEMPLATE_DIR) not in sys.path:
    sys.path.insert(0, str(TEMPLATE_DIR))

from gateway.cache_profiles import prepare_cache_request  # noqa: E402
from gateway.response_cache import ResponseCacheStore  # noqa: E402


def _make_identity(user_content: str):
    payload = {
        "model": "DeepSeek-V4.1-Flash-1017",
        "temperature": 0.0,
        "messages": [{"role": "user", "content": user_content}],
    }
    return prepare_cache_request(
        "exact-chat-v1",
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        canonical_model_id="http://127.0.0.1:9999/v1/chat/completions|DeepSeek-V4.1-Flash-1017",
    )


def _sample_body(text: str = "ok") -> bytes:
    return json.dumps(
        {
            "id": "chatcmpl-1",
            "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        },
        separators=(",", ":"),
    ).encode("utf-8")


class ResponseCacheResilienceTests(unittest.TestCase):
    def test_put_sync_is_immediately_visible_on_lookup_and_preserves_first_writer_wins(self) -> None:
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

                # Second write to same key must not overwrite first writer.
                self.assertTrue(store.put_sync(ident, _sample_body("second")))
                hit2 = store.lookup(ident.cache_key)
                self.assertIsNotNone(hit2)
                assert hit2 is not None
                self.assertEqual(json.loads(hit2.body)["choices"][0]["message"]["content"], "first")
            finally:
                store.close()

    def test_lookup_self_heals_corrupt_compressed_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path)
            try:
                ident = _make_identity("corrupt row")
                self.assertTrue(store.put_sync(ident, _sample_body("valid")))
                # Corrupt the compressed blob in-place.
                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    "UPDATE llm_responses SET response_blob = ? WHERE cache_key = ?",
                    (b"not-valid-zlib-bytes", ident.cache_key),
                )
                conn.commit()
                conn.close()

                # Lookup must return None instead of crashing, and delete the corrupt row.
                self.assertIsNone(store.lookup(ident.cache_key))
                conn2 = sqlite3.connect(str(db_path))
                count = conn2.execute(
                    "SELECT COUNT(*) FROM llm_responses WHERE cache_key = ?",
                    (ident.cache_key,),
                ).fetchone()[0]
                conn2.close()
                self.assertEqual(count, 0)

                # Subsequent write can now repopulate the same key cleanly.
                self.assertTrue(store.put_sync(ident, _sample_body("healed")))
                healed = store.lookup(ident.cache_key)
                self.assertIsNotNone(healed)
                assert healed is not None
                self.assertEqual(json.loads(healed.body)["choices"][0]["message"]["content"], "healed")
            finally:
                store.close()

    def test_writer_loop_drains_batch_with_stop_sentinel_and_close_never_deadlocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path)
            idents = [_make_identity(f"msg-{i}") for i in range(12)]
            for idx, ident in enumerate(idents):
                self.assertTrue(store.enqueue(ident, _sample_body(f"ans-{idx}")))
            # Immediately close while items are still in queue so _STOP lands in the same batch.
            store.close()
            # Calling close() a second time must be an idempotent no-op (never deadlocks).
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
                real_open = store._open_connection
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

    def test_lookup_never_deletes_on_source_count_mismatch_codec_mismatch_or_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "llm-responses.sqlite3"
            store = ResponseCacheStore(db_path, start_writer=False)
            try:
                self.assertIsNone(store._writer_thread)
                ident = _make_identity("mismatch check")
                self.assertTrue(store.put_sync(ident, _sample_body("valid")))

                # Query with mismatched expected_source_count must return None AND preserve the row.
                self.assertIsNone(store.lookup(ident.cache_key, expected_source_count=99))
                self.assertIsNotNone(store.lookup(ident.cache_key, expected_source_count=0))

                # Future codec must return None AND preserve the row.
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

                # Corrupt row with allow_self_heal=False (read-only) must NOT be deleted.
                conn3 = sqlite3.connect(str(db_path))
                conn3.execute(
                    "UPDATE llm_responses SET response_codec = 'zlib-v1', response_blob = ? WHERE cache_key = ?",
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
            # 1. Missing DB in read_only=True must NOT create file or parent dir.
            missing_db = Path(tmp) / "nonexistent" / "llm-responses.sqlite3"
            ro_missing = ResponseCacheStore(missing_db, read_only=True)
            try:
                ident = _make_identity("ro missing")
                self.assertIsNone(ro_missing.lookup(ident.cache_key))
                self.assertFalse(ro_missing.put_sync(ident, _sample_body("nope")))
                self.assertFalse(ro_missing.enqueue(ident, _sample_body("nope")))
                self.assertFalse(missing_db.exists())
                self.assertFalse(missing_db.parent.exists())
            finally:
                ro_missing.close()

            # 2. Existing 0o444 DB in read_only=True must open cleanly and never write/chmod.
            db_path = Path(tmp) / "ro.sqlite3"
            ident = _make_identity("ro existing")
            rw = ResponseCacheStore(db_path, start_writer=False)
            self.assertTrue(rw.put_sync(ident, _sample_body("seeded")))
            rw.close()
            db_path.chmod(0o444)
            try:
                ro = ResponseCacheStore(db_path, read_only=True)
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


if __name__ == "__main__":
    unittest.main()
