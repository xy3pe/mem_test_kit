"""Opt-in real upstream-engine tests; models use a local deterministic server."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from template.evaluation.contracts.benchmark import HistoryEvent
from template.evaluation.contracts.sut import AddRequest, BuildState, SUTScope, SearchRequest
from template.evaluation.sut.http_client import HTTPMemorySUT, SUTHTTPError


class EmbeddingFixture(BaseHTTPRequestHandler):
    calls = []
    barrier = None
    lock = threading.Lock()
    active = 0
    peak_active = 0

    @classmethod
    def reset_concurrency(cls, count=None):
        with cls.lock:
            cls.active = 0
            cls.peak_active = 0
            cls.barrier = None if count is None else threading.Barrier(count)

    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).calls.append(payload)
        with type(self).lock:
            type(self).active += 1
            type(self).peak_active = max(type(self).peak_active, type(self).active)
        try:
            if type(self).barrier is not None and not any(
                "[provider-refusal]" in text for text in payload["input"]
            ):
                type(self).barrier.wait(timeout=5)
            if any("[provider-refusal]" in text for text in payload["input"]):
                body = b'{"error":{"message":"fixture refused input"}}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            vectors = []
            for index, text in enumerate(payload["input"]):
                digest = hashlib.sha256(text.encode()).digest()
                vector = [(digest[i % 32] + 1) / 256 for i in range(1024)]
                vectors.append({"index": index, "embedding": vector})
            body = json.dumps({"data": vectors, "usage": {"prompt_tokens": 7 * len(vectors), "completion_tokens": 0, "total_tokens": 7 * len(vectors)}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            with type(self).lock:
                type(self).active -= 1


@unittest.skipUnless(os.getenv("MEM2_NATIVE_TEST_ROOT"), "set MEM2_NATIVE_TEST_ROOT to fixed upstream checkouts")
class NativeEngineIntegrationTests(unittest.TestCase):
    def test_available_native_engines_http_persistence_provenance_usage(self):
        root = Path(os.environ["MEM2_NATIVE_TEST_ROOT"]).resolve()
        repository = Path(__file__).resolve().parents[4]
        source_dirs = {"resurface": "Resurface", "mnemotree": "mnemotree"}
        model = ThreadingHTTPServer(("127.0.0.1", 0), EmbeddingFixture)
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            for kind, directory in source_dirs.items():
                with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                    data_root = Path(temporary)
                    with socket.socket() as sock:
                        sock.bind(("127.0.0.1", 0))
                        port = sock.getsockname()[1]
                    log = (data_root / "service.log").open("w+")
                    env = {**os.environ, "PYTHONPATH": str(repository / "template"), "MEM2_SUT_TOKEN": "fixture-token", "EMBED_API_KEY": "fixture-embedding"}
                    command = [sys.executable, "-m", "evaluation.scripts.serve_memory_sut", "--kind", kind, "--source-root", str(root / directory), "--root", str(data_root / "stores"), "--port", str(port), "--embedding-url", f"http://127.0.0.1:{model.server_port}/v1"]
                    client = HTTPMemorySUT(f"http://127.0.0.1:{port}", token="fixture-token", timeout_seconds=20)
                    def start():
                        process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT)
                        deadline = time.monotonic() + 30
                        while time.monotonic() < deadline and process.poll() is None:
                            try:
                                client.describe()
                                return process
                            except SUTHTTPError:
                                time.sleep(0.1)
                        process.terminate()
                        process.wait(timeout=10)
                        log.seek(0)
                        self.fail(f"{kind} service did not start: {log.read()}")
                    process = start()
                    try:
                        for source, timestamp in (("beam", "January-10-2024"), ("longmemeval", "2024-01-01T00:00:00"), ("locomo_refined", "2024-01-02T00:00:00Z"), ("personamem", None)):
                            store_id = hashlib.sha256(f"{kind}-{source}".encode()).hexdigest()
                            scope = SUTScope("native-fixture", source, store_id, 1, "b" * 64, "fixture")
                            client.create(scope)
                            for index, role in enumerate(("user", "assistant", "system")):
                                event = HistoryEvent(f"{source}:e{index}", str(index), f"{source}:session", role, f"My favorite fruit is mango number {index}.", timestamp)
                                request = AddRequest(scope, f"request-{index}", event, "c" * 64)
                                client.add(request)
                                client.add(request)
                            status = client.seal(store_id)
                            self.assertEqual(status.build_state, BuildState.COMPLETED)
                            self.assertEqual(status.completed_operations, 3)
                            result = client.search(SearchRequest(store_id, source + ":q", source + ":search", "What is my favorite fruit?", 100))
                            self.assertEqual(result.requested_top_n, 100)
                            self.assertTrue(result.items)
                            self.assertTrue(result.shortfall_reason)
                            self.assertTrue(all(item.source_event_ids for item in result.items))
                            self.assertTrue(all("mango" in item.content for item in result.items))
                            observations = client.read_observations(store_id, watermark=result.observation_watermark)
                            model_rows = [row for row in observations if row.work_kind == "embedding"]
                            self.assertTrue(model_rows or any(row.work_kind == "native_embedding_cache" and row.metadata["hit_count"] > 0 for row in observations))
                            self.assertTrue(all(row.usage_status == "observed" for row in model_rows))
                            self.assertTrue(all(row.usage["total_tokens"] > 0 for row in model_rows))
                            self.assertTrue(model_rows == [] or any(row.operation_id.startswith("request-") for row in model_rows))
                            before = [(item.native_id, item.content, item.source_event_ids) for item in result.items]
                            process.terminate()
                            process.wait(timeout=10)
                            process = start()
                            self.assertEqual(client.status(store_id).build_state, BuildState.COMPLETED)
                            restored = client.search(SearchRequest(store_id, source + ":q2", source + ":search2", "What is my favorite fruit?", 100))
                            self.assertEqual([(item.native_id, item.content, item.source_event_ids) for item in restored.items], before)
                            client.delete(store_id)
                            with self.assertRaises(SUTHTTPError):
                                client.search(SearchRequest(store_id, "deleted", "deleted", "fruit", 100))
                        with self.subTest(provider_refusal=kind):
                            scope = SUTScope("native-fixture", "refused", hashlib.sha256(kind.encode()).hexdigest(), 1, "b" * 64, "fixture")
                            client.create(scope)
                            request = AddRequest(scope, "refused-add", HistoryEvent("refused-event", "turn", "session", "user", "[provider-refusal] My favorite fruit is mango."), "c" * 64)
                            if kind == "resurface":
                                client.add(request)
                                status = client.seal(scope.store_id)
                                self.assertEqual(status.build_state, BuildState.DEGRADED)
                                result = client.search(SearchRequest(scope.store_id, "refused-q", "refused-search", "favorite fruit mango", 100))
                                self.assertTrue(result.degraded)
                                self.assertTrue(result.items)
                                self.assertEqual(result.items[0].source_event_ids, ("refused-event",))
                                watermark = result.observation_watermark
                            else:
                                with self.assertRaises(SUTHTTPError):
                                    client.add(request)
                                status = client.seal(scope.store_id)
                                self.assertEqual(status.build_state, BuildState.FAILED)
                                with self.assertRaises(SUTHTTPError):
                                    client.add(request)
                                watermark = status.observation_watermark
                            observations = client.read_observations(scope.store_id, watermark=watermark)
                            failures = [row for row in observations if row.work_kind == "embedding" and row.state == "failed"]
                            self.assertTrue(failures)
                            self.assertTrue(all(row.metadata["http_status"] == 400 and row.usage_status == "missing" and not row.usage for row in failures))
                            add_failures = [row for row in failures if row.operation_id == "refused-add"]
                            self.assertEqual(len(add_failures), 1)
                    finally:
                        if process.poll() is None:
                            process.terminate()
                        process.wait(timeout=10)
                        log.close()
            self.assertTrue(all(call["model"] == "BAAI/bge-m3" and "dimensions" not in call for call in EmbeddingFixture.calls))
        finally:
            model.shutdown()
            model.server_close()
            thread.join()

    def test_adapters_preserve_official_service_results(self):
        root = Path(os.environ["MEM2_NATIVE_TEST_ROOT"]).resolve()
        for kind, directory in (("resurface", "Resurface"), ("mnemotree", "mnemotree")):
            with self.subTest(kind=kind):
                process = subprocess.run(
                    [sys.executable, "-c", "from tests.integration.evaluation.sut.test_native_engines import compare_official_service; import sys; compare_official_service(sys.argv[1], sys.argv[2])", kind, str(root / directory)],
                    capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    def test_different_stores_overlap_through_real_native_threads(self):
        root = Path(os.environ["MEM2_NATIVE_TEST_ROOT"]).resolve()
        repository = Path(__file__).resolve().parents[4]
        model = ThreadingHTTPServer(("127.0.0.1", 0), EmbeddingFixture)
        model_thread = threading.Thread(target=model.serve_forever, daemon=True)
        model_thread.start()
        try:
            for kind, directory in (("resurface", "Resurface"), ("mnemotree", "mnemotree")):
                with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                    data_root = Path(temporary)
                    with socket.socket() as sock:
                        sock.bind(("127.0.0.1", 0))
                        port = sock.getsockname()[1]
                    log = (data_root / "service.log").open("w+")
                    env = {
                        **os.environ,
                        "PYTHONPATH": str(repository / "template"),
                        "MEM2_SUT_TOKEN": "fixture-token",
                        "EMBED_API_KEY": "fixture-embedding",
                    }
                    command = [
                        sys.executable, "-m", "evaluation.scripts.serve_memory_sut",
                        "--kind", kind,
                        "--source-root", str(root / directory),
                        "--root", str(data_root / "stores"),
                        "--port", str(port),
                        "--embedding-url", f"http://127.0.0.1:{model.server_port}/v1",
                    ]
                    client = HTTPMemorySUT(
                        f"http://127.0.0.1:{port}",
                        token="fixture-token",
                        timeout_seconds=30,
                    )
                    process = subprocess.Popen(
                        command,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                    try:
                        deadline = time.monotonic() + 30
                        while time.monotonic() < deadline and process.poll() is None:
                            try:
                                client.describe()
                                break
                            except SUTHTTPError:
                                time.sleep(0.1)
                        else:
                            log.seek(0)
                            self.fail(f"{kind} service did not start: {log.read()}")

                        stores = []
                        for index in range(4):
                            scope = SUTScope(
                                "concurrency-fixture",
                                f"{kind}-history-{index}",
                                hashlib.sha256(f"{kind}-{index}".encode()).hexdigest(),
                                1,
                                "b" * 64,
                                "fixture",
                            )
                            client.create(scope)
                            stores.append(scope)

                        EmbeddingFixture.reset_concurrency(4)
                        with ThreadPoolExecutor(max_workers=4) as executor:
                            futures = [
                                executor.submit(
                                    HTTPMemorySUT(
                                        f"http://127.0.0.1:{port}",
                                        token="fixture-token",
                                        timeout_seconds=30,
                                    ).add,
                                    AddRequest(
                                        scope,
                                        f"request-{index}",
                                        HistoryEvent(
                                            f"event-{index}",
                                            str(index),
                                            f"session-{index}",
                                            "user",
                                            f"My favorite fruit is mango number {index}.",
                                        ),
                                        "c" * 64,
                                    ),
                                )
                                for index, scope in enumerate(stores)
                            ]
                            for future in futures:
                                future.result(timeout=30)
                        self.assertEqual(EmbeddingFixture.peak_active, 4)

                        statuses = [client.seal(scope.store_id) for scope in stores]
                        self.assertTrue(all(status.build_state is BuildState.COMPLETED for status in statuses))

                        EmbeddingFixture.reset_concurrency(4)
                        with ThreadPoolExecutor(max_workers=4) as executor:
                            futures = [
                                executor.submit(
                                    HTTPMemorySUT(
                                        f"http://127.0.0.1:{port}",
                                        token="fixture-token",
                                        timeout_seconds=30,
                                    ).search,
                                    SearchRequest(
                                        scope.store_id,
                                        f"query-{index}",
                                        f"retrieval-{index}",
                                        f"favorite fruit mango number {index}",
                                        10,
                                    ),
                                )
                                for index, scope in enumerate(stores)
                            ]
                            concurrent = [future.result(timeout=30) for future in futures]
                        self.assertEqual(EmbeddingFixture.peak_active, 4)

                        EmbeddingFixture.reset_concurrency()
                        for index, (scope, concurrent_result) in enumerate(zip(stores, concurrent)):
                            serial = client.search(
                                SearchRequest(
                                    scope.store_id,
                                    f"query-{index}-serial",
                                    f"retrieval-{index}-serial",
                                    f"favorite fruit mango number {index}",
                                    10,
                                )
                            )
                            fields = lambda result: [
                                (
                                    item.native_id,
                                    item.content,
                                    item.score,
                                    item.source_event_ids,
                                )
                                for item in result.items
                            ]
                            self.assertEqual(fields(concurrent_result), fields(serial))
                            self.assertEqual(concurrent_result.degraded, serial.degraded)
                            self.assertEqual(concurrent_result.shortfall_reason, serial.shortfall_reason)
                            observations = client.read_observations(
                                scope.store_id,
                                watermark=client.status(scope.store_id).observation_watermark,
                            )
                            add_rows = [
                                row for row in observations
                                if row.work_kind == "embedding"
                                and row.operation_id == f"request-{index}"
                            ]
                            search_rows = [
                                row for row in observations
                                if row.work_kind == "embedding"
                                and row.operation_id.startswith(f"retrieval-{index}")
                            ]
                            self.assertTrue(add_rows)
                            self.assertTrue(search_rows)
                            self.assertTrue(all(row.store_id == scope.store_id for row in observations))
                    finally:
                        if process.poll() is None:
                            process.terminate()
                        process.wait(timeout=10)
                        log.close()
        finally:
            model.shutdown()
            model.server_close()
            model_thread.join()


def compare_official_service(kind, source_root):
    """Compare the public upstream handler with the adapter in an isolated process."""
    import asyncio
    from contextlib import AsyncExitStack
    from dataclasses import replace
    import httpx
    from template.evaluation.contracts.native_suts import native_semantics
    from template.evaluation.sut.third_party import NATIVE_ENGINES, native_message, verify_source

    verify_source(kind, Path(source_root))
    model = ThreadingHTTPServer(("127.0.0.1", 0), EmbeddingFixture)
    thread = threading.Thread(target=model.serve_forever, daemon=True)
    thread.start()
    observations = []
    provider = {"base_url": f"http://127.0.0.1:{model.server_port}/v1", "token": "fixture"}
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        native_root = directory / "adapter"
        native_root.mkdir()
        native = NATIVE_ENGINES[kind](native_root, native_semantics(kind), provider, lambda **row: observations.append(row))
        reference_engine = None
        if kind == "resurface":
            from app.config import load
            from app.main import make_app
            from core.embedder import HttpEmbedder
            from unittest.mock import patch
            settings = replace(load(), db_path=str(directory / "reference.sqlite"), api_key="fixture",
                               recall_paths=("keyword", "dense"), embed_max_concurrency=64)
            reference_embedder = HttpEmbedder(model="BAAI/bge-m3", dim=1024,
                base_url=provider["base_url"], api_key="fixture")
            with patch("app.main._build_embedder", return_value=reference_embedder):
                app = make_app(settings)
                # lifespan resolves the provider when entered, so keep the patch below too.
            add_path, search_path = "/add", "/search"
        else:
            from mnemotree.engine import EvidenceEngine
            from mnemotree.providers.embeddings import OpenAIEmbedder
            from mnemotree.service.app import create_app
            reference_embedder = OpenAIEmbedder(model="BAAI/bge-m3", dimensions=1024, revision="fixture",
                api_key="fixture", base_url=provider["base_url"], batch_size=10,
                timeout=15, max_attempts=3, max_total_wait=20, send_dimensions=False)
            reference_engine = EvidenceEngine(directory / "reference.sqlite", embedder=reference_embedder)
            app = create_app(reference_engine, api_key="fixture")
            add_path, search_path = "/v1/memories/add", "/v1/memories/search"
        events = [{"event_id": f"e{i}", "turn_id": str(i), "session_id": f"s{i // 8}",
                   "role": "user" if i % 2 == 0 else "assistant",
                   "timestamp": f"2024-01-{i + 1:02}T12:00:00Z",
                   "content": f"Remember mango fact {i}. Yesterday I visited the orchard. " +
                              (f"Orchid {i} grows near the orange grove. " * (360 if i % 5 == 0 else 4))}
                  for i in range(24)]
        async def reference_requests():
            async with AsyncExitStack() as stack:
                if kind == "resurface":
                    from unittest.mock import patch
                    stack.enter_context(patch("app.main._build_embedder", return_value=reference_embedder))
                    await stack.enter_async_context(app.router.lifespan_context(app))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://official",
                                             headers={"Authorization": "Bearer fixture"}) as client:
                    for i, event in enumerate(events):
                        response = await client.post(add_path, json={"user_id": "parity", "request_id": f"r{i}",
                            "session_id": event["session_id"], "messages": [native_message(event)]})
                        response.raise_for_status()
                    results = []
                    for question, top_n in (("Where do mango and orchids grow?", 100),
                                            ("What happened yesterday at the orchard?", 7),
                                            ("What are my preferences about the orange grove?", 100)):
                        response = await client.post(search_path, json={"user_id": "parity", "query": question, "top_k": top_n})
                        response.raise_for_status()
                        results.append(response.json()["data"])
                    return results
        try:
            for i, event in enumerate(events):
                native.add("parity", f"r{i}", event)
            native.complete("parity")
            reference_results = asyncio.run(reference_requests())
            for (question, top_n), expected in zip((("Where do mango and orchids grow?", 100),
                                                   ("What happened yesterday at the orchard?", 7),
                                                   ("What are my preferences about the orange grove?", 100)), reference_results):
                actual = native.search("parity", question, top_n)["data"]
                fields = ("id", "content", "score")
                assert [{key: row[key] for key in fields} for row in actual] == [{key: row[key] for key in fields} for row in expected], kind
            if kind == "resurface":
                assert native.core.config.embed_max_concurrency == settings.embed_max_concurrency
            else:
                assert native.engine.chunk_size == 1200 and native.engine.chunk_overlap == 200
                assert native.engine.counter.encoding.name == "o200k_base"
            assert max(len(call["input"]) for call in EmbeddingFixture.calls) <= 10
        finally:
            native.close()
            if reference_engine:
                reference_engine.close()
            model.shutdown()
            model.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
