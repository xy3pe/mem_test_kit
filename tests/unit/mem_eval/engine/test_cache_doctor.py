from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path

from mem_eval.engine.cache_doctor import (
    CacheEvictOptions,
    CacheScanOptions,
    evict_cache_keys,
    scan_cache,
    trace_sample,
)
from mem_eval.engine.cache_doctor import (
    main as cache_doctor_main,
)
from mem_eval.model_access.common_call import ModelCallContext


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


def _cache_key(prompt: str) -> bytes:
    payload = {
        "model": "DeepSeek-V4.1-Flash-1017",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).digest()


def _init_cache_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 2")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_responses (
            cache_key BLOB PRIMARY KEY,
            response_codec TEXT NOT NULL,
            response_blob BLOB NOT NULL,
            response_sha256 BLOB NOT NULL,
            raw_size INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            upstream_id TEXT DEFAULT '',
            provider_model TEXT DEFAULT '',
            orig_upstream_elapsed_ms REAL
        )
        """
    )
    conn.commit()
    return conn


@dataclass(frozen=True)
class _RowSpec:
    created_at: int = 1_700_000_000
    upstream_id: str = ""
    provider_model: str = ""
    orig_upstream_elapsed_ms: float | None = None
    replace: bool = False


def _put_row(
    conn: sqlite3.Connection,
    cache_key: bytes,
    body: bytes,
    spec: _RowSpec = _RowSpec(),
) -> None:
    verb = "INSERT OR REPLACE" if spec.replace else "INSERT OR IGNORE"
    conn.execute(
        f"""
        {verb} INTO llm_responses (
            cache_key, response_codec, response_blob, response_sha256,
            raw_size, created_at, upstream_id, provider_model, orig_upstream_elapsed_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cache_key,
            "zlib-v1",
            zlib.compress(body),
            hashlib.sha256(body).digest(),
            len(body),
            spec.created_at,
            spec.upstream_id,
            spec.provider_model,
            spec.orig_upstream_elapsed_ms,
        ),
    )
    conn.commit()


class CacheDoctorTests(unittest.TestCase):
    def test_trace_scan_and_confirmed_evict_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "cache.sqlite3"
            audit_dir = root / "audit"
            audit_dir.mkdir()
            audit_file = audit_dir / "api_audit.jsonl"

            good_key = _cache_key("good prompt")
            dirty_json_key = _cache_key("dirty json prompt")
            corrupt_blob_key = _cache_key("corrupt blob prompt")

            conn = _init_cache_db(db_path)
            try:
                _put_row(
                    conn,
                    good_key,
                    _chat_body('[{"content":"ok"}]'),
                    _RowSpec(
                        created_at=1_700_000_100,
                        upstream_id="up-primary",
                        provider_model="DeepSeek-V4.1-Flash-1017",
                        orig_upstream_elapsed_ms=120.5,
                    ),
                )
                _put_row(
                    conn,
                    dirty_json_key,
                    _chat_body("not-valid-json-for-extract"),
                    _RowSpec(
                        created_at=1_700_000_200,
                        upstream_id="up-bad",
                        provider_model="DeepSeek-Old",
                        orig_upstream_elapsed_ms=340.0,
                    ),
                )
                _put_row(
                    conn,
                    corrupt_blob_key,
                    _chat_body('[{"content":"temp"}]'),
                    _RowSpec(
                        created_at=1_700_000_300,
                        upstream_id="up-bad",
                        provider_model="DeepSeek-Old",
                        orig_upstream_elapsed_ms=210.0,
                    ),
                )
                # Corrupt one stored blob directly to verify scan detects zlib corruption.
                conn.execute(
                    "UPDATE llm_responses SET response_blob = ? WHERE cache_key = ?",
                    (b"not-zlib", corrupt_blob_key),
                )
                conn.commit()
            finally:
                conn.close()

            workflow_rows = (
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
                    "cache_key_sha256": dirty_json_key.hex(),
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
                    "cache_key_sha256": good_key.hex(),
                    "protocol_issue": "",
                    "elapsed_ms": 0.9,
                    "gateway_upstream_elapsed_ms": 0.0,
                },
            )
            audit_file.write_text(
                "\n".join(json.dumps(row) for row in workflow_rows) + "\n",
                encoding="utf-8",
            )

            # 1. Trace sample joins audit rows with SQLite v2 provenance read-only.
            traced = trace_sample([audit_dir], query_id="q-42", cache_db=db_path)
            self.assertEqual(traced["attempt_count"], 2)
            self.assertEqual(traced["by_stage"]["extract"]["protocol_issues"], 1)
            self.assertEqual(traced["attempts"][0]["cache_row"]["upstream_id"], "up-bad")
            self.assertEqual(traced["attempts"][0]["cache_row"]["provider_model"], "DeepSeek-Old")
            self.assertEqual(traced["attempts"][1]["cache_row"]["upstream_id"], "up-primary")

            # 2. Scan detects both corrupt zlib row and extract protocol_issue + audit match.
            scanned = scan_cache(
                db_path,
                CacheScanOptions(audit_paths=[audit_dir], stage="extract"),
            )
            self.assertEqual(scanned["schema_version"], 2)
            self.assertEqual(scanned["total_rows"], 3)
            self.assertEqual(scanned["dirty_count"], 2)
            self.assertEqual(
                set(scanned["dirty_keys"]),
                {dirty_json_key.hex(), corrupt_blob_key.hex()},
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
                CacheEvictOptions(cache_keys=scanned["dirty_keys"], confirm=False),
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
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "cache.sqlite3"
            audit_file = root / "api_audit.jsonl"

            healed_key = _cache_key("healed prompt")
            old_dirty_body = _chat_body("bad-not-json")
            new_clean_body = _chat_body('[{"content":"healed"}]')
            still_dirty_keys = [_cache_key(f"still-dirty-{i}") for i in range(3)]

            conn = _init_cache_db(db_path)
            try:
                _put_row(conn, healed_key, old_dirty_body)
                _put_row(
                    conn,
                    healed_key,
                    new_clean_body,
                    _RowSpec(
                        replace=True,
                        upstream_id="up-healed",
                        provider_model="DeepSeek-V4.1-Flash-1017",
                        orig_upstream_elapsed_ms=95.0,
                    ),
                )
                for key in still_dirty_keys:
                    _put_row(conn, key, _chat_body("still-broken-json"))
            finally:
                conn.close()

            ctx = ModelCallContext(run_id="r1", sample_id="real-sample-99", query_id="q-99")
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
                    "cache_key_sha256": healed_key.hex(),
                    "response_body_sha256": hashlib.sha256(old_dirty_body).hexdigest(),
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
                    "cache_key_sha256": healed_key.hex(),
                    "response_body_sha256": hashlib.sha256(new_clean_body).hexdigest(),
                    "protocol_issue": "",
                    "elapsed_ms": 95.0,
                },
            ]
            audit_file.write_text(
                "\n".join(json.dumps(r) for r in audit_rows) + "\n",
                encoding="utf-8",
            )

            # 1. trace_sample matches real ModelCallContext.audit_fields() ("sample" key).
            traced = trace_sample([audit_file], sample_id="real-sample-99", cache_db=db_path)
            self.assertEqual(traced["attempt_count"], 2)
            self.assertEqual(traced["attempts"][1]["cache_row"]["upstream_id"], "up-healed")

            # 2. Healed row is NOT falsely flagged by historical audit protocol_issue,
            #    and dirty_keys stays untruncated even when limit_dirty=1.
            scanned = scan_cache(
                db_path,
                CacheScanOptions(audit_paths=[audit_file], stage="extract", limit_dirty=1),
            )
            self.assertNotIn(healed_key.hex(), scanned["dirty_keys"])
            self.assertEqual(scanned["dirty_count"], 3)
            self.assertEqual(len(scanned["dirty_rows"]), 1)
            self.assertTrue(scanned["dirty_rows_truncated"])
            self.assertEqual(len(scanned["dirty_keys"]), 3)
            self.assertEqual(
                set(scanned["dirty_keys"]),
                {key.hex() for key in still_dirty_keys},
            )

            # 3. Chunked eviction handles >500 keys without hitting SQLite variable limit.
            many_keys = [
                hashlib.sha256(f"synthetic-key-{i}".encode()).hexdigest() for i in range(620)
            ]
            many_keys.extend(key.hex() for key in still_dirty_keys)
            evicted = evict_cache_keys(
                db_path,
                CacheEvictOptions(cache_keys=many_keys, confirm=True),
            )
            self.assertEqual(evicted["matched_count"], 3)
            self.assertEqual(evicted["deleted_count"], 3)
            self.assertEqual(scan_cache(db_path)["total_rows"], 1)


if __name__ == "__main__":
    unittest.main()
