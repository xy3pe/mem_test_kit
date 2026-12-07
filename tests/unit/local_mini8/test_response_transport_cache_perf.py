import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
TEMPLATE_DIR = REPO_ROOT / "template"
for _p in (str(MINI8_DIR), str(TEMPLATE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.model_access.common_call import HttpResponse  # noqa: E402
import response_transport as rt  # noqa: E402


class _FakeEmbedUpstream:
    def __init__(self) -> None:
        self.calls = 0

    def post_json(self, url, *, headers, payload, timeout):
        self.calls += 1
        data = [
            {"index": i, "embedding": [float(len(t))] * 8}
            for i, t in enumerate(payload["input"])
        ]
        return HttpResponse(200, {}, json.dumps({"data": data}).encode("utf-8"))


class ResponseTransportCachePerfTests(unittest.TestCase):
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
        self.upstream = _FakeEmbedUpstream()
        self.transport = rt.LocalTransport(self.upstream, embedding_dimensions=8)

    def tearDown(self) -> None:
        rt.close_vector_readers()
        self.env.stop()
        self.temp.cleanup()

    def _embed(self, texts: list[str]) -> HttpResponse:
        return self.transport.post_json(
            "http://unit.invalid/v1/embeddings",
            headers={"X-Mem2-Stage": "embedding"},
            payload={"model": "bge-m3", "input": texts},
            timeout=5.0,
        )

    def test_embedding_cache_reuses_sqlite_reader_and_skips_json_roundtrip(self) -> None:
        first = self._embed(["alpha", "beta"])
        self.assertEqual(first.header("X-Mem2-Cache-Status"), "miss")
        self.assertEqual(self.upstream.calls, 1)

        real_connect = sqlite3.connect
        connect_calls = 0

        def counting_connect(*args, **kwargs):
            nonlocal connect_calls
            connect_calls += 1
            return real_connect(*args, **kwargs)

        with patch.object(rt.sqlite3, "connect", counting_connect):
            # First hit opens the thread-local reader connection (already open from first call, so 0 new opens!).
            for _ in range(5):
                resp = self._embed(["alpha", "beta"])
                self.assertEqual(resp.header("X-Mem2-Cache-Status"), "hit")
                self.assertIsNone(resp._body)
                parsed = resp.json()
                self.assertEqual(len(parsed["data"]), 2)
                self.assertEqual(parsed["data"][0]["embedding"][0], 5.0)
                self.assertEqual(parsed["data"][1]["embedding"][0], 4.0)
        self.assertEqual(connect_calls, 0)
        self.assertEqual(self.upstream.calls, 1)

        # Lazy .body still serializes valid JSON for HTTP proxy callers.
        hit = self._embed(["alpha"])
        self.assertEqual(json.loads(hit.body)["data"][0]["embedding"][0], 5.0)

    def test_short_lived_threads_reuse_bounded_pool_and_close_cleanly_cross_thread(self) -> None:
        # Warm cache with 2 entries, then clear pool to start counting from zero.
        self._embed(["alpha", "beta"])
        rt.close_vector_readers()

        real_connect = sqlite3.connect
        opened_conns: list[sqlite3.Connection] = []
        opened_lock = threading.Lock()

        def tracking_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            with opened_lock:
                opened_conns.append(conn)
            return conn

        errors: list[BaseException] = []

        def worker_once() -> None:
            try:
                resp = self._embed(["alpha"])
                self.assertEqual(resp.header("X-Mem2-Cache-Status"), "hit")
                self.assertEqual(resp.json()["data"][0]["embedding"][0], 5.0)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        with patch.object(rt.sqlite3, "connect", tracking_connect):
            # Simulate 25 sequential short-lived ThreadingHTTPServer request threads:
            # all 25 must reuse the exact same single pooled connection (no FD leak!).
            for _ in range(25):
                t = threading.Thread(target=worker_once)
                t.start()
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(opened_conns), 1)

            # Main-thread close_vector_readers() must actually close the worker-created
            # connection without ProgrammingError (check_same_thread=False).
            rt.close_vector_readers()
            with self.assertRaises(sqlite3.ProgrammingError):
                opened_conns[0].execute("SELECT 1")

            # Subsequent thread after mid-run close_vector_readers() opens a fresh connection cleanly.
            t = threading.Thread(target=worker_once)
            t.start()
            t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(opened_conns), 2)

            # Pool size is strictly capped at _VECTOR_READER_POOL_MAXSIZE under burst concurrency.
            with patch.object(rt, "_VECTOR_READER_POOL_MAXSIZE", 2):
                rt.close_vector_readers()
                barrier = threading.Barrier(4)
                burst_errors: list[BaseException] = []

                def burst_worker() -> None:
                    try:
                        db_path = rt.init_vectors()
                        with rt._borrow_vector_reader(db_path) as conn:
                            conn.execute("SELECT 1").fetchone()
                            barrier.wait(timeout=5.0)
                    except BaseException as exc:  # pragma: no cover
                        burst_errors.append(exc)

                threads = [threading.Thread(target=burst_worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(burst_errors, [])
                pooled = sum(pool.qsize() for _, pool in rt._VECTOR_READER_POOLS.values())
                self.assertLessEqual(pooled, 2)


if __name__ == "__main__":
    unittest.main()
