import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path

from template.evaluation.control.cache_doctor import (
    evict_cache_keys,
    scan_cache,
    trace_sample,
)
from template.evaluation.scripts.cache_doctor import main as cache_doctor_main
from template.gateway.cache_profiles import canonical_json_bytes, prepare_cache_request
from template.gateway.response_cache import ResponseCacheStore


def _chat_body(content: str, *, finish_reason: str = "stop") -> bytes:
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
        }
    ).encode("utf-8")


def _identity(prompt: str):
    payload = {
        "model": "DeepSeek-V4.1-Flash-1017",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }
    return prepare_cache_request(
        "exact-chat-v1",
        canonical_json_bytes(payload),
        canonical_model_id="deepseek-v4.1-flash-1017",
    )


class CacheDoctorTests(unittest.TestCase):
    def test_trace_scan_and_confirmed_evict_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "cache.sqlite3"
            audit_dir = root / "audit"
            audit_dir.mkdir()
            audit_file = audit_dir / "api_audit.jsonl"

            good_id = _identity("good prompt")
            dirty_json_id = _identity("dirty json prompt")
            corrupt_blob_id = _identity("corrupt blob prompt")

            now_values = iter([1700000100.0, 1700000200.0, 1700000300.0])
            store = ResponseCacheStore(
                db_path,
                start_writer=False,
                now=lambda: next(now_values),
            )
            try:
                self.assertTrue(
                    store.put_sync(
                        good_id,
                        _chat_body('[{"content":"ok"}]'),
                        upstream_id="up-primary",
                        provider_model="DeepSeek-V4.1-Flash-1017",
                        orig_upstream_elapsed_ms=120.5,
                    )
                )
                self.assertTrue(
                    store.put_sync(
                        dirty_json_id,
                        _chat_body("not-valid-json-for-extract"),
                        upstream_id="up-bad",
                        provider_model="DeepSeek-Old",
                        orig_upstream_elapsed_ms=340.0,
                    )
                )
                self.assertTrue(
                    store.put_sync(
                        corrupt_blob_id,
                        _chat_body('[{"content":"temp"}]'),
                        upstream_id="up-bad",
                        provider_model="DeepSeek-Old",
                        orig_upstream_elapsed_ms=210.0,
                    )
                )
            finally:
                store.close()

            # Corrupt one stored blob directly to verify scan detects zlib corruption.
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE llm_responses SET response_blob = ? WHERE cache_key = ?",
                (b"not-zlib", corrupt_blob_id.cache_key),
            )
            conn.commit()
            conn.close()

            audit_file.write_text(
                "\n".join(
                    json.dumps(row)
                    for row in (
                        {
                            "event": "model_call_attempt",
                            "query_id": "q-42",
                            "sample_id": "s-42",
                            "stage": "extract",
                            "status": "success",
                            "attempt": 1,
                            "model": "DeepSeek-V4.1-Flash-1017",
                            "cache_status": "hit",
                            "gateway_cache_action": "default",
                            "cache_key_sha256": dirty_json_id.cache_key.hex(),
                            "protocol_issue": "invalid_json",
                            "elapsed_ms": 1.2,
                            "gateway_upstream_elapsed_ms": 0.0,
                        },
                        {
                            "event": "model_call_attempt",
                            "query_id": "q-42",
                            "sample_id": "s-42",
                            "stage": "answer",
                            "status": "success",
                            "attempt": 1,
                            "model": "DeepSeek-V4.1-Flash-1017",
                            "cache_status": "hit",
                            "gateway_cache_action": "default",
                            "cache_key_sha256": good_id.cache_key.hex(),
                            "protocol_issue": "",
                            "elapsed_ms": 0.9,
                            "gateway_upstream_elapsed_ms": 0.0,
                        },
                    )
                )
                + "\n",
                encoding="utf-8",
            )

            # 1. Trace sample joins audit rows with SQLite v2 provenance read-only.
            traced = trace_sample([audit_dir], query_id="q-42", cache_db=db_path)
            self.assertEqual(traced["attempt_count"], 2)
            self.assertEqual(traced["by_stage"]["extract"]["protocol_issues"], 1)
            self.assertEqual(
                traced["attempts"][0]["cache_row"]["upstream_id"], "up-bad"
            )
            self.assertEqual(
                traced["attempts"][0]["cache_row"]["provider_model"], "DeepSeek-Old"
            )
            self.assertEqual(
                traced["attempts"][1]["cache_row"]["upstream_id"], "up-primary"
            )

            # 2. Scan detects both corrupt zlib row and extract protocol_issue + audit match.
            scanned = scan_cache(
                db_path,
                audit_paths=[audit_dir],
                stage="extract",
            )
            self.assertEqual(scanned["schema_version"], 2)
            self.assertEqual(scanned["total_rows"], 3)
            self.assertEqual(scanned["dirty_count"], 2)
            self.assertEqual(
                set(scanned["dirty_keys"]),
                {dirty_json_id.cache_key.hex(), corrupt_blob_id.cache_key.hex()},
            )
            self.assertEqual(
                scanned["dirty_reason_counts"],
                {
                    "protocol_issue:invalid_json": 1,
                    "zlib_decompress_error": 1,
                },
            )
            self.assertEqual(len(scanned["provenance_breakdown"]), 2)

            # 3. Evict rejects empty filter and defaults to dry-run.
            with self.assertRaises(ValueError):
                evict_cache_keys(db_path)

            dry = evict_cache_keys(
                db_path,
                cache_keys=scanned["dirty_keys"],
                confirm=False,
            )
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["matched_count"], 2)
            self.assertEqual(dry["deleted_count"], 0)
            self.assertEqual(scan_cache(db_path)["total_rows"], 3)

            # 4. CLI scan --output-keys + evict --keys-file --confirm-evict deletes only dirty rows.
            keys_file = root / "dirty.txt"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cache_doctor_main(
                    [
                        "scan",
                        "--cache-db",
                        str(db_path),
                        "--audit",
                        str(audit_dir),
                        "--output-keys",
                        str(keys_file),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(keys_file.read_text(encoding="utf-8").splitlines()), 2)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cache_doctor_main(
                    [
                        "evict",
                        "--cache-db",
                        str(db_path),
                        "--keys-file",
                        str(keys_file),
                        "--confirm-evict",
                    ]
                )
            self.assertEqual(rc2, 0)
            evict_out = json.loads(buf2.getvalue())
            self.assertFalse(evict_out["dry_run"])
            self.assertEqual(evict_out["deleted_count"], 2)

            after = scan_cache(db_path)
            self.assertEqual(after["total_rows"], 1)
            self.assertEqual(after["dirty_count"], 0)

    def test_sample_field_self_healed_audit_untruncated_keys_and_chunked_evict(
        self,
    ) -> None:
        from template.evaluation.model_access.common_call import ModelCallContext

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "cache.sqlite3"
            audit_file = root / "api_audit.jsonl"

            healed_id = _identity("healed prompt")
            old_dirty_body = _chat_body("bad-not-json")
            new_clean_body = _chat_body('[{"content":"healed"}]')
            still_dirty_ids = [_identity(f"still-dirty-{i}") for i in range(3)]

            store = ResponseCacheStore(db_path, start_writer=False)
            try:
                # Row was previously dirty, then refreshed to clean body.
                self.assertTrue(store.put_sync(healed_id, old_dirty_body))
                self.assertTrue(
                    store.put_sync(
                        healed_id,
                        new_clean_body,
                        replace=True,
                        upstream_id="up-healed",
                        provider_model="DeepSeek-V4.1-Flash-1017",
                        orig_upstream_elapsed_ms=95.0,
                    )
                )
                for item in still_dirty_ids:
                    self.assertTrue(
                        store.put_sync(item, _chat_body("still-broken-json"))
                    )
            finally:
                store.close()

            ctx = ModelCallContext(
                run_id="r1", sample_id="real-sample-99", query_id="q-99"
            )
            audit_rows = [
                {
                    "event": "model_call_attempt",
                    **ctx.audit_fields(),
                    "stage": "extract",
                    "status": "error",
                    "attempt": 1,
                    "model": "DeepSeek-V4.1-Flash-1017",
                    "cache_status": "hit",
                    "gateway_cache_action": "default",
                    "cache_key_sha256": healed_id.cache_key.hex(),
                    "response_body_sha256": hashlib.sha256(
                        old_dirty_body
                    ).hexdigest(),
                    "protocol_issue": "invalid_json",
                    "elapsed_ms": 1.0,
                },
                {
                    "event": "model_call_attempt",
                    **ctx.audit_fields(),
                    "stage": "extract",
                    "status": "success",
                    "attempt": 2,
                    "model": "DeepSeek-V4.1-Flash-1017",
                    "cache_status": "miss",
                    "gateway_cache_action": "refresh",
                    "cache_key_sha256": healed_id.cache_key.hex(),
                    "response_body_sha256": hashlib.sha256(
                        new_clean_body
                    ).hexdigest(),
                    "protocol_issue": "",
                    "elapsed_ms": 95.0,
                },
            ]
            audit_file.write_text(
                "\n".join(json.dumps(r) for r in audit_rows) + "\n",
                encoding="utf-8",
            )

            # 1. trace_sample matches real ModelCallContext.audit_fields() ("sample" key).
            traced = trace_sample(
                [audit_file], sample_id="real-sample-99", cache_db=db_path
            )
            self.assertEqual(traced["attempt_count"], 2)
            self.assertEqual(
                traced["attempts"][1]["cache_row"]["upstream_id"], "up-healed"
            )

            # 2. Healed row is NOT falsely flagged by historical audit protocol_issue,
            #    and dirty_keys stays untruncated even when limit_dirty=1.
            scanned = scan_cache(
                db_path,
                audit_paths=[audit_file],
                stage="extract",
                limit_dirty=1,
            )
            self.assertNotIn(healed_id.cache_key.hex(), scanned["dirty_keys"])
            self.assertEqual(scanned["dirty_count"], 3)
            self.assertEqual(len(scanned["dirty_rows"]), 1)
            self.assertTrue(scanned["dirty_rows_truncated"])
            self.assertEqual(len(scanned["dirty_keys"]), 3)
            self.assertEqual(
                set(scanned["dirty_keys"]),
                {item.cache_key.hex() for item in still_dirty_ids},
            )

            # 3. Chunked eviction handles >500 keys without hitting SQLite variable limit.
            many_keys = [
                hashlib.sha256(f"synthetic-key-{i}".encode()).hexdigest()
                for i in range(620)
            ]
            many_keys.extend(item.cache_key.hex() for item in still_dirty_ids)
            evicted = evict_cache_keys(
                db_path, cache_keys=many_keys, confirm=True
            )
            self.assertEqual(evicted["matched_count"], 3)
            self.assertEqual(evicted["deleted_count"], 3)
            self.assertEqual(scan_cache(db_path)["total_rows"], 1)


if __name__ == "__main__":
    unittest.main()
