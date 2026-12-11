"""Unit tests for ``response_transport``, ``response_cache_db``, and vector reader pooling."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.model_access.common_call import HttpResponse
from mem_eval_gateway.cache import CACHE_KEY_VERSION, canonical_json_bytes
from mem_eval_workbench.daily import response_cache_db as cache_db
from mem_eval_workbench.daily import response_transport as rt


class _FakeUpstream:
    def __init__(self, *, embed_dim: int = 1024) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reasoning = False
        self.content = "recorded text"
        self.embed_dim = embed_dim

    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        _ = headers, timeout
        self.calls.append((url, dict(payload)))
        if "input" in payload:
            data = [
                {"index": i, "embedding": [float(len(text))] * self.embed_dim}
                for i, text in reversed(list(enumerate(payload["input"])))
            ]
            doc: dict[str, Any] = {"data": data}
        else:
            message: dict[str, Any] = {"content": self.content}
            if self.reasoning:
                message["reasoning_content"] = "unexpected"
            doc = {
                "id": "full-response",
                "choices": [{"message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
            }
        return HttpResponse(200, {}, json.dumps(doc).encode())


class ResponseTransportCacheTests(unittest.TestCase):
    """Tests for cross-restart LLM/embedding cache, refresh, and SQLite PRAGMA setup."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        env = {
            "MINI8_CACHE_DIR": self.temp.name,
            "MINI8_EMBED_DIGEST": "vector-revision-1",
            "API_BASE": "http://example.invalid/v1",
            "MINI8_LLM_RPM": "60000",
        }
        self.env = patch.dict(os.environ, env)
        self.env.start()
        rt.close_llm_stores()
        rt.close_vector_readers()
        rt.init_vectors()
        self.upstream = _FakeUpstream()
        self.transport = rt.LocalTransport(self.upstream)

    def tearDown(self) -> None:
        rt.close_llm_stores()
        rt.close_vector_readers()
        self.env.stop()
        self.temp.cleanup()

    def _chat(self, limit: int = 65536, *, cache_action: str = "default") -> HttpResponse:
        headers = {
            "X-MemEval-Stage": "answer",
            "X-MemEval-Cache-Profile": "exact-chat-v1",
        }
        if cache_action != "default":
            headers["X-MemEval-Cache-Action"] = cache_action
        return self.transport.post_json(
            "http://example.invalid/v1/chat/completions",
            headers=headers,
            payload={
                "model": rt.MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": limit,
            },
            timeout=1.0,
        )

    def _embed(self, texts: list[str]) -> HttpResponse:
        return self.transport.post_json(
            "http://unit.invalid/v1/embeddings",
            headers={"X-MemEval-Stage": "embedding"},
            payload={"model": "test", "input": texts},
            timeout=1.0,
        )

    def test_restarts_preserve_full_response_and_changed_request_misses(self) -> None:
        first = self._chat()
        rt.close_llm_stores()

        def _reject(_content: str) -> str:
            return "new-parser-rejects"

        with patch.dict(os.environ, {"SUT_COMMIT": "different-commit"}):
            self.transport.response_check = _reject
            second = self._chat()
            self.assertEqual(second.body, first.body)
            self.assertEqual(second.header("X-MemEval-Cache-Status"), "hit")
        self.assertEqual(len(self.upstream.calls), 1)
        self.assertEqual(self._chat(8192).header("X-MemEval-Cache-Status"), "miss")

    def test_thinking_violation_is_never_cached(self) -> None:
        self.upstream.reasoning = True
        self.assertEqual(self._chat().status_code, 422)
        rt.close_llm_stores()
        self.upstream.reasoning = False
        self.assertEqual(self._chat().header("X-MemEval-Cache-Status"), "miss")

    def test_embedding_partial_miss_preserves_duplicates_and_order(self) -> None:
        self._embed(["a", "bb"])
        mixed = self._embed(["bb", "ccc", "a", "ccc"])
        self.assertEqual(self.upstream.calls[-1][1]["input"], ["ccc"])
        self.assertEqual([x["embedding"][0] for x in mixed.json()["data"]], [2, 3, 1, 3])
        self.assertEqual(self._embed(["ccc", "bb"]).header("X-MemEval-Cache-Status"), "hit")
        with patch.dict(os.environ, {"MINI8_EMBED_DIGEST": "different-digest"}):
            self.assertEqual(self._embed(["a"]).header("X-MemEval-Cache-Status"), "miss")

    def test_cache_action_refresh_overwrites_row_and_records_provenance(self) -> None:
        self.upstream.content = "first-answer"
        first = self._chat()
        self.assertEqual(first.header("X-MemEval-Cache-Status"), "miss")
        key_hex = first.header("X-MemEval-Cache-Key-Sha256")
        self.assertEqual(len(key_hex), 64)

        self.upstream.content = "refreshed-answer"
        refreshed = self._chat(cache_action="refresh")
        self.assertEqual(refreshed.header("X-MemEval-Cache-Status"), "miss")
        self.assertEqual(refreshed.header("X-MemEval-Cache-Action"), "refresh")
        self.assertEqual(refreshed.header("X-MemEval-Cache-Key-Sha256"), key_hex)
        self.assertEqual(
            refreshed.json()["choices"][0]["message"]["content"],
            "refreshed-answer",
        )

        rt.close_llm_stores()
        hit = self._chat()
        self.assertEqual(hit.header("X-MemEval-Cache-Status"), "hit")
        self.assertEqual(hit.json()["choices"][0]["message"]["content"], "refreshed-answer")
        store = rt.llm_store(read_only=True)
        row = store.lookup(bytes.fromhex(key_hex))
        self.assertIsNotNone(row)
        if row is not None:
            self.assertEqual(row.upstream_id, "http://example.invalid/v1/chat/completions")
            self.assertEqual(row.provider_model, rt.MODEL)
            self.assertIsNotNone(row.orig_upstream_elapsed_ms)

        bad = self._chat(cache_action="bogus")
        self.assertEqual(bad.status_code, 400)

    def test_vector_and_admission_sqlite_set_user_version_and_wal(self) -> None:
        rt.acquire_llm_key_slot(deadline=None)
        for db_name in ("embedding-vectors.sqlite3", "provider-admission.sqlite3"):
            db_path = Path(self.temp.name) / db_name
            self.assertTrue(db_path.is_file(), f"Missing {db_name}")
            conn = sqlite3.connect(str(db_path))
            try:
                user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
                journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            finally:
                conn.close()
            self.assertEqual(user_ver, 1)
            self.assertEqual(journal, "wal")

    def test_legacy_url_cache_model_id_matches_pre_pr70_key_without_400(self) -> None:
        legacy_pin = "http://legacy.example/v1/chat/completions"
        payload = {
            "model": rt.MODEL,
            "messages": [{"role": "user", "content": "legacy pin test"}],
            "max_tokens": 256,
        }
        expected_key_doc = {
            "cache_key_version": CACHE_KEY_VERSION,
            "profile_id": "exact-chat-v1",
            "request": {**payload, "model": f"{legacy_pin}|{rt.MODEL}"},
        }
        expected_key_hex = hashlib.sha256(canonical_json_bytes(expected_key_doc)).hexdigest()
        headers = {
            "X-MemEval-Stage": "answer",
            "X-MemEval-Cache-Profile": "exact-chat-v1",
        }
        with patch.dict(os.environ, {"MINI8_CACHE_MODEL_ID": legacy_pin}, clear=False):
            self.assertEqual(
                cache_db.resolve_llm_cache_namespace(rt.MODEL),
                f"{legacy_pin}|{rt.MODEL}",
            )
            r1 = self.transport.post_json(
                "http://new-host.invalid/v1/chat/completions",
                headers=headers,
                payload=payload,
                timeout=1.0,
            )
            r2 = self.transport.post_json(
                "https://new-host.invalid/v1/chat/completions",
                headers=headers,
                payload=payload,
                timeout=1.0,
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.header("X-MemEval-Cache-Status"), "miss")
        self.assertEqual(r1.header("X-MemEval-Cache-Key-Sha256"), expected_key_hex)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.header("X-MemEval-Cache-Status"), "hit")
        self.assertEqual(r2.header("X-MemEval-Cache-Key-Sha256"), expected_key_hex)
        self.assertEqual(len(self.upstream.calls), 1)

    def test_default_llm_and_embedding_caches_are_protocol_agnostic(self) -> None:
        llm_headers = {
            "X-MemEval-Stage": "answer",
            "X-MemEval-Cache-Profile": "exact-chat-v1",
        }
        llm_payload = {
            "model": rt.MODEL,
            "messages": [{"role": "user", "content": "http vs https llm"}],
        }
        env_clean = {
            k: v
            for k, v in os.environ.items()
            if k not in {"MINI8_CACHE_MODEL_ID", "MINI8_EMBED_CACHE_MODEL_ID"}
        }
        with patch.dict(os.environ, env_clean, clear=True):
            llm_http = self.transport.post_json(
                "http://relay.invalid/v1/chat/completions",
                headers=llm_headers,
                payload=llm_payload,
                timeout=1.0,
            )
            llm_https = self.transport.post_json(
                "https://relay.invalid/v1/chat/completions",
                headers=llm_headers,
                payload=llm_payload,
                timeout=1.0,
            )
            self.assertEqual(llm_http.header("X-MemEval-Cache-Status"), "miss")
            self.assertEqual(llm_https.header("X-MemEval-Cache-Status"), "hit")
            self.assertEqual(
                llm_http.header("X-MemEval-Cache-Key-Sha256"),
                llm_https.header("X-MemEval-Cache-Key-Sha256"),
            )

            emb_http = self.transport.post_json(
                "http://embed.invalid:11434/v1/embeddings",
                headers={"X-MemEval-Stage": "embedding"},
                payload={"model": "bge-m3:567m", "input": ["alpha", "beta"]},
                timeout=1.0,
            )
            emb_https = self.transport.post_json(
                "https://embed.invalid:11434/v1/embeddings",
                headers={"X-MemEval-Stage": "embedding"},
                payload={"model": "bge-m3:567m", "input": ["alpha", "beta"]},
                timeout=1.0,
            )
            self.assertEqual(emb_http.header("X-MemEval-Cache-Status"), "miss")
            self.assertEqual(emb_https.header("X-MemEval-Cache-Status"), "hit")
            self.assertEqual(len(self.upstream.calls), 2)

        with patch.dict(os.environ, {"MINI8_EMBED_CACHE_MODEL_ID": "custom-embed-ns"}, clear=False):
            emb_override = self.transport.post_json(
                "https://embed.invalid:11434/v1/embeddings",
                headers={"X-MemEval-Stage": "embedding"},
                payload={"model": "bge-m3:567m", "input": ["alpha"]},
                timeout=1.0,
            )
            self.assertEqual(emb_override.header("X-MemEval-Cache-Status"), "miss")
            self.assertEqual(len(self.upstream.calls), 3)


class ResponseTransportPoolPerfTests(unittest.TestCase):
    """Tests for bounded vector reader connection pool and zero-copy JSON hits."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {
                "MINI8_CACHE_DIR": self.temp.name,
                "MINI8_EMBED_DIGEST": "perf-test-digest",
                "MINI8_EMBED_DIMENSIONS": "8",
            },
        )
        self.env.start()
        rt.close_vector_readers()
        rt.init_vectors()
        self.upstream = _FakeUpstream(embed_dim=8)
        self.transport = rt.LocalTransport(self.upstream, embedding_dimensions=8)

    def tearDown(self) -> None:
        rt.close_vector_readers()
        self.env.stop()
        self.temp.cleanup()

    def _embed(self, texts: list[str]) -> HttpResponse:
        return self.transport.post_json(
            "http://unit.invalid/v1/embeddings",
            headers={"X-MemEval-Stage": "embedding"},
            payload={"model": "bge-m3", "input": texts},
            timeout=5.0,
        )

    def test_embedding_cache_reuses_sqlite_reader_and_skips_json_roundtrip(self) -> None:
        first = self._embed(["alpha", "beta"])
        self.assertEqual(first.header("X-MemEval-Cache-Status"), "miss")
        self.assertEqual(len(self.upstream.calls), 1)

        real_connect = sqlite3.connect
        connect_calls = 0

        def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            nonlocal connect_calls
            connect_calls += 1
            return real_connect(*args, **kwargs)

        with patch.object(cache_db.sqlite3, "connect", counting_connect):
            for _ in range(5):
                resp = self._embed(["alpha", "beta"])
                self.assertEqual(resp.header("X-MemEval-Cache-Status"), "hit")
                with patch.object(json, "loads", side_effect=AssertionError("unexpected parse")):
                    parsed = resp.json()
                self.assertEqual(parsed["data"][0]["embedding"][0], 5.0)
                self.assertEqual(parsed["data"][1]["embedding"][0], 4.0)
        self.assertEqual(connect_calls, 0)
        self.assertEqual(len(self.upstream.calls), 1)

        hit = self._embed(["alpha"])
        self.assertEqual(json.loads(hit.body)["data"][0]["embedding"][0], 5.0)

    def test_short_lived_threads_reuse_bounded_pool_and_close_cross_thread(self) -> None:
        self._embed(["alpha", "beta"])
        rt.close_vector_readers()

        real_connect = sqlite3.connect
        opened_conns: list[sqlite3.Connection] = []
        opened_lock = threading.Lock()

        def tracking_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            conn = real_connect(*args, **kwargs)
            with opened_lock:
                opened_conns.append(conn)
            return conn

        errors: list[BaseException] = []

        def worker_once() -> None:
            try:
                resp = self._embed(["alpha"])
                self.assertEqual(resp.header("X-MemEval-Cache-Status"), "hit")
                self.assertEqual(resp.json()["data"][0]["embedding"][0], 5.0)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with patch.object(cache_db.sqlite3, "connect", tracking_connect):
            for _ in range(15):
                worker = threading.Thread(target=worker_once)
                worker.start()
                worker.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(opened_conns), 1)

            rt.close_vector_readers()
            with self.assertRaises(sqlite3.ProgrammingError):
                opened_conns[0].execute("SELECT 1")

            worker2 = threading.Thread(target=worker_once)
            worker2.start()
            worker2.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(opened_conns), 2)

            with patch.object(cache_db, "_VECTOR_READER_POOL_MAXSIZE", 2):
                rt.close_vector_readers()
                barrier = threading.Barrier(4)
                burst_errors: list[BaseException] = []

                def burst_worker() -> None:
                    try:
                        db_path = rt.init_vectors()
                        if db_path is not None:
                            with rt.borrow_vector_reader(db_path) as conn:
                                conn.execute("SELECT 1").fetchone()
                                barrier.wait(timeout=5.0)
                    except BaseException as exc:  # noqa: BLE001
                        burst_errors.append(exc)

                threads = [threading.Thread(target=burst_worker) for _ in range(4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()
                self.assertEqual(burst_errors, [])
                self.assertLessEqual(cache_db.vector_reader_pool_size(), 2)


if __name__ == "__main__":
    unittest.main()
