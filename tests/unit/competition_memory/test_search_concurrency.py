import asyncio
import tempfile
import threading
import unittest
from pathlib import Path

from aml_adapter.admission import AdmissionController, request_digest
from aml_adapter.models import AddRequest, SearchRequest
from aml_adapter.service import MemoryService
from aml_adapter.state import Ledger


def add_payload(request_id="r1", user="u1", session="s1", content="mango"):
    return {
        "request_id": request_id,
        "user_id": user,
        "session_id": session,
        "messages": [
            {"role": "user", "content": content, "timestamp": 1704067200000}
        ],
    }


class FakeBackend:
    fingerprint = "search-concurrency-unit"
    persistent = True

    def __init__(self):
        self.memories = {}
        self.add_calls = []
        self.search_calls = []
        self.lock = threading.Lock()
        self.search_active = 0
        self.search_max_active = 0
        self.block_search = False
        self.search_started = threading.Event()
        self.release_search = threading.Event()

    def add(self, request, generation):
        with self.lock:
            self.add_calls.append((request.user_id, request.request_id, generation))
            target = self.memories.setdefault((request.user_id, generation), [])
            for message in request.messages:
                target.append({
                    "id": f"{generation}-{len(target)}",
                    "content": message.content,
                    "score": 1.0,
                })

    def search(self, request, generation):
        with self.lock:
            self.search_calls.append((request.user_id, generation))
            self.search_active += 1
            self.search_max_active = max(self.search_max_active, self.search_active)
            self.search_started.set()
        try:
            if self.block_search:
                self.release_search.wait(5)
            with self.lock:
                return list(self.memories.get((request.user_id, generation), []))
        finally:
            with self.lock:
                self.search_active -= 1

    def close(self):
        return None


class AdmissionConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_user_searches_overlap(self):
        admission = AdmissionController(max_concurrency=64, max_waiting=256)
        release = asyncio.Event()
        all_started = asyncio.Event()
        active = 0
        max_active = 0

        async def runner():
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            if active == 16:
                all_started.set()
            await release.wait()
            active -= 1
            return {"data": []}

        tasks = [asyncio.create_task(admission.search("same-user", runner)) for _ in range(16)]
        await asyncio.wait_for(all_started.wait(), 1)
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(max_active, 16)

    async def test_queued_add_runs_before_later_search(self):
        admission = AdmissionController(max_concurrency=8, max_waiting=32)
        first_search_started = asyncio.Event()
        release_search = asyncio.Event()
        add_started = asyncio.Event()
        release_add = asyncio.Event()
        later_search_started = asyncio.Event()
        starts = []

        async def first_search():
            starts.append("search-1")
            first_search_started.set()
            await release_search.wait()
            return {"data": []}

        async def add():
            starts.append("add-2")
            add_started.set()
            await release_add.wait()
            return {"success": True}

        async def later_search():
            starts.append("search-3")
            later_search_started.set()
            return {"data": []}

        search_one = asyncio.create_task(admission.search("u1", first_search))
        await first_search_started.wait()
        add_task = asyncio.create_task(admission.add("u1", "r2", "d2", add))
        await asyncio.sleep(0)
        search_three = asyncio.create_task(admission.search("u1", later_search))
        await asyncio.sleep(0)

        release_search.set()
        await asyncio.wait_for(add_started.wait(), 1)
        self.assertFalse(later_search_started.is_set())
        release_add.set()
        await asyncio.gather(search_one, add_task, search_three)
        self.assertEqual(starts, ["search-1", "add-2", "search-3"])

    async def test_same_user_adds_remain_serial_and_ordered(self):
        admission = AdmissionController(max_concurrency=8, max_waiting=32)
        starts = []
        active = 0
        max_active = 0
        release = asyncio.Event()

        def make_runner(name):
            async def run():
                nonlocal active, max_active
                starts.append(name)
                active += 1
                max_active = max(max_active, active)
                await release.wait()
                active -= 1
                return {"name": name}
            return run

        tasks = [
            asyncio.create_task(admission.add("u1", name, name, make_runner(name)))
            for name in ("a", "b", "c")
        ]
        await asyncio.sleep(0.05)
        self.assertEqual(starts, ["a"])
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(starts, ["a", "b", "c"])
        self.assertEqual(max_active, 1)

    async def test_cancelled_queued_search_does_not_block_add(self):
        admission = AdmissionController(max_concurrency=4, max_waiting=32)
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        add_started = asyncio.Event()
        release_add = asyncio.Event()
        later_started = asyncio.Event()

        async def first():
            first_started.set()
            await release_first.wait()
            return {"data": []}

        async def add():
            add_started.set()
            await release_add.wait()
            return {"success": True}

        async def later():
            later_started.set()
            return {"data": []}

        first_task = asyncio.create_task(admission.search("u1", first))
        await first_started.wait()
        add_task = asyncio.create_task(admission.add("u1", "r1", "d1", add))
        await asyncio.sleep(0)
        queued_search = asyncio.create_task(admission.search("u1", later))
        await asyncio.sleep(0)
        queued_search.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued_search

        release_first.set()
        await asyncio.wait_for(add_started.wait(), 1)
        release_add.set()
        await asyncio.gather(first_task, add_task)
        retry_search = await admission.search("u1", later)
        self.assertEqual(retry_search, {"data": []})
        self.assertTrue(later_started.is_set())

    async def test_capacity_still_limits_unique_requests(self):
        admission = AdmissionController(max_concurrency=1, max_waiting=0)
        first_started = asyncio.Event()
        release = asyncio.Event()

        async def blocked():
            first_started.set()
            await release.wait()
            return {"data": []}

        first = asyncio.create_task(admission.search("u1", blocked))
        await first_started.wait()
        with self.assertRaises(Exception) as raised:
            await admission.search("u2", blocked)
        self.assertEqual((raised.exception.status, raised.exception.code),
                         (429, "capacity_exceeded"))
        release.set()
        await first


class MemoryServiceConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_dirty_searches_rebuild_once(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger = Ledger(Path(temp) / "state.db", "search-concurrency-dirty")
            request = AddRequest.model_validate(add_payload())
            ledger.prepare(request, request_digest(request), "stale-generation")
            backend = FakeBackend()
            service = MemoryService(backend, ledger, max_concurrency=64)

            searches = [
                service.search(SearchRequest(query="mango", user_id="u1", top_k=100))
                for _ in range(16)
            ]
            results = await asyncio.gather(*searches)
            self.assertTrue(all(result["data"] for result in results))
            self.assertEqual(len(backend.add_calls), 1)
            self.assertEqual(ledger.user("u1")["dirty"], 0)
            ledger.close()

    async def test_clean_same_user_searches_reach_backend_concurrently(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger = Ledger(Path(temp) / "state.db", "search-concurrency-clean")
            backend = FakeBackend()
            service = MemoryService(backend, ledger, max_concurrency=64)
            await service.add(AddRequest.model_validate(add_payload()))

            backend.block_search = True
            tasks = [
                asyncio.create_task(service.search(
                    SearchRequest(query="mango", user_id="u1", top_k=100)
                ))
                for _ in range(16)
            ]
            await asyncio.to_thread(backend.search_started.wait, 2)
            for _ in range(100):
                if backend.search_max_active == 16:
                    break
                await asyncio.sleep(0.01)
            backend.release_search.set()
            await asyncio.gather(*tasks)
            self.assertEqual(backend.search_max_active, 16)
            ledger.close()


if __name__ == "__main__":
    unittest.main()
