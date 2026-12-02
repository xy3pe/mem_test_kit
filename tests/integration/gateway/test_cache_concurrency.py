import json
import tempfile
import threading
import unittest
from pathlib import Path

from template.gateway.cache_metrics import CacheMetrics
from template.gateway.cache_profiles import prepare_cache_request
from template.gateway.response_cache import ResponseCacheStore


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def identity(prompt, source_id=UUID_A):
    payload = {
        "model": "GLM-test",
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"[ID: {source_id}]\nmemory"},
        ],
        "reasoning_effort": "high",
    }
    return prepare_cache_request(
        "exact-chat-v1",
        json.dumps(payload).encode(),
        canonical_model_id="GLM-test",
    )


def response_body(source_id=UUID_A, label="candidate"):
    content = json.dumps([{"content": label, "source_id": source_id}])
    return json.dumps(
        {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    ).encode()


class CacheConcurrencyTests(unittest.TestCase):
    def test_full_writer_queue_drops_without_blocking_response(self) -> None:
        class BlockingStore(ResponseCacheStore):
            def __init__(self, *args, **kwargs):
                self.write_started = threading.Event()
                self.release_write = threading.Event()
                super().__init__(*args, **kwargs)

            def _write_batch(self, connection, batch):
                self.write_started.set()
                self.release_write.wait(timeout=5)
                super()._write_batch(connection, batch)

        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "cache.sqlite3"
            metrics = CacheMetrics()
            store = BlockingStore(
                path,
                reader_connections=1,
                writer_queue_size=1,
                write_wait_seconds=0.01,
                metrics=metrics,
            )
            first = identity("first")
            second = identity("second")
            third = identity("third")
            try:
                self.assertTrue(store.enqueue(first, response_body()))
                self.assertTrue(store.write_started.wait(timeout=2))
                self.assertTrue(store.enqueue(second, response_body()))
                self.assertFalse(store.enqueue(third, response_body()))
            finally:
                store.release_write.set()
                store.close()
            snapshot = metrics.snapshot(
                pending_writes=0,
                mode="read-write-required",
            )
            self.assertEqual(snapshot["write_eligible"], 3)
            self.assertEqual(snapshot["write_inserted"], 2)
            self.assertEqual(snapshot["write_dropped"], 1)
            self.assertFalse(snapshot["complete"])

    def test_multiple_readers_and_first_writer_wins(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path = root / "cache.sqlite3"
            cache_identity = identity("stable prompt")
            metrics = CacheMetrics()
            store = ResponseCacheStore(
                path,
                reader_connections=8,
                writer_queue_size=128,
                metrics=metrics,
            )
            first = response_body(label="first")
            second = response_body(label="second")
            threads = [
                threading.Thread(target=store.enqueue, args=(cache_identity, body))
                for body in (first, second)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            store.close()

            reader_store = ResponseCacheStore(
                path,
                reader_connections=8,
                writer_queue_size=128,
            )
            results = []
            threads = [
                threading.Thread(
                    target=lambda: results.append(
                        reader_store.lookup(
                            cache_identity.cache_key,
                            expected_source_count=cache_identity.source_count,
                        )
                    )
                )
                for _ in range(16)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            reader_store.close()

            self.assertEqual(len(results), 16)
            self.assertTrue(all(result is not None for result in results))
            self.assertEqual(results[0].body, results[-1].body)
            self.assertIn(results[0].body, {first, second})
            snapshot = metrics.snapshot(pending_writes=0, mode="read-write-required")
            self.assertTrue(snapshot["complete"])
            self.assertEqual(snapshot["write_inserted"], 1)
            self.assertEqual(snapshot["write_existing"], 1)

    def test_close_drains_many_queued_writes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path = root / "cache.sqlite3"
            identities = [identity(f"prompt-{index}") for index in range(100)]
            metrics = CacheMetrics()
            store = ResponseCacheStore(
                path,
                reader_connections=2,
                writer_queue_size=128,
                metrics=metrics,
            )
            for item in identities:
                self.assertTrue(store.enqueue(item, response_body()))
            store.close()

            reader_store = ResponseCacheStore(
                path,
                reader_connections=2,
                writer_queue_size=128,
            )
            try:
                for item in identities:
                    self.assertIsNotNone(reader_store.lookup(item.cache_key))
            finally:
                reader_store.close()
            snapshot = metrics.snapshot(pending_writes=0, mode="read-write-required")
            self.assertTrue(snapshot["complete"])
            self.assertEqual(snapshot["write_inserted"], 100)

    def test_two_stores_share_one_sqlite_with_first_writer_wins(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "cache.sqlite3"
            first_store = ResponseCacheStore(path, writer_queue_size=64)
            second_store = ResponseCacheStore(path, writer_queue_size=64)
            shared = identity("shared prompt")
            first_body = response_body(label="first-store")
            second_body = response_body(label="second-store")
            barrier = threading.Barrier(2)

            def write(store, body):
                barrier.wait()
                self.assertTrue(store.enqueue(shared, body))

            threads = [
                threading.Thread(target=write, args=(first_store, first_body)),
                threading.Thread(target=write, args=(second_store, second_body)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            first_store.close()
            second_store.close()

            reader = ResponseCacheStore(path)
            try:
                cached = reader.lookup(
                    shared.cache_key,
                    expected_source_count=shared.source_count,
                )
            finally:
                reader.close()
            self.assertIsNotNone(cached)
            self.assertIn(cached.body, {first_body, second_body})

    def test_source_count_mismatch_is_a_read_miss(self) -> None:

        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "cache.sqlite3"
            item = identity("prompt", UUID_A)
            store = ResponseCacheStore(path)
            self.assertTrue(store.enqueue(item, response_body()))
            store.close()

            reader = ResponseCacheStore(path)
            try:
                self.assertIsNone(
                    reader.lookup(item.cache_key, expected_source_count=2)
                )
                self.assertEqual(reader.metrics.read_errors, 1)
            finally:
                reader.close()


if __name__ == "__main__":
    unittest.main()
