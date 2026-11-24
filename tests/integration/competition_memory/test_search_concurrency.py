import asyncio
import tempfile
import threading
import unittest

import httpx

from aml_adapter.app import create_app

KEY = "test-only-memory-key"
AUTH = {"Authorization": "Bearer " + KEY}


def add_payload(request_id="r1", user="u1", session="s1", content="mango"):
    return {
        "request_id": request_id,
        "user_id": user,
        "session_id": session,
        "messages": [
            {"role": "user", "content": content, "timestamp": 1704067200000}
        ],
    }


class BlockingBackend:
    fingerprint = "search-concurrency-integration"
    persistent = True

    def __init__(self):
        self.lock = threading.Lock()
        self.memories = {}
        self.add_calls = []
        self.add_active = 0
        self.add_max_active = 0
        self.search_active = 0
        self.search_max_active = 0
        self.block_add = False
        self.block_search = False
        self.add_started = threading.Event()
        self.release_add = threading.Event()
        self.search_started = threading.Event()
        self.release_search = threading.Event()

    def add(self, request, generation):
        with self.lock:
            self.add_calls.append((request.request_id, generation))
            self.add_active += 1
            self.add_max_active = max(self.add_max_active, self.add_active)
        try:
            if self.block_add:
                self.add_started.set()
                self.release_add.wait(5)
            with self.lock:
                target = self.memories.setdefault((request.user_id, generation), [])
                for message in request.messages:
                    target.append({
                        "id": f"{generation}-{len(target)}",
                        "content": message.content,
                        "score": 1.0,
                    })
        finally:
            with self.lock:
                self.add_active -= 1

    def search(self, request, generation):
        with self.lock:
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


class SearchConcurrencyApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = BlockingBackend()
        self.app = create_app(
            backend=self.backend,
            state_dir=self.temp.name,
            api_key=KEY,
            concurrency=64,
            max_waiting=256,
        )
        self.lifespan = self.app.router.lifespan_context(self.app)
        await self.lifespan.__aenter__()
        transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self):
        self.backend.release_add.set()
        self.backend.release_search.set()
        await self.client.aclose()
        await self.lifespan.__aexit__(None, None, None)
        self.temp.cleanup()

    async def add(self, value=None):
        return await self.client.post("/add", json=value or add_payload(), headers=AUTH)

    async def search(self, user="u1"):
        return await self.client.post(
            "/search",
            headers=AUTH,
            json={"query": "mango", "user_id": user, "top_k": 100},
        )

    async def test_24_same_user_searches_reach_backend_together(self):
        self.assertTrue((await self.add()).status_code == 200)
        self.backend.block_search = True
        tasks = [asyncio.create_task(self.search()) for _ in range(24)]
        await asyncio.to_thread(self.backend.search_started.wait, 2)
        for _ in range(100):
            if self.backend.search_max_active == 24:
                break
            await asyncio.sleep(0.01)
        health = await self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.backend.release_search.set()
        responses = await asyncio.gather(*tasks)
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertEqual(self.backend.search_max_active, 24)

    async def test_add_waits_for_active_search(self):
        self.assertTrue((await self.add()).status_code == 200)
        self.backend.block_search = True
        search = asyncio.create_task(self.search())
        await asyncio.to_thread(self.backend.search_started.wait, 2)
        add = asyncio.create_task(self.add(add_payload("r2", content="pear")))
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.backend.add_calls), 1)
        self.backend.release_search.set()
        search_response, add_response = await asyncio.gather(search, add)
        self.assertEqual(search_response.status_code, 200)
        self.assertEqual(add_response.status_code, 200)

    async def test_search_waits_for_add_and_sees_new_generation(self):
        self.assertTrue((await self.add()).status_code == 200)
        self.backend.block_add = True
        add = asyncio.create_task(self.add(add_payload("r2", content="pear")))
        await asyncio.to_thread(self.backend.add_started.wait, 2)
        search = asyncio.create_task(self.search())
        await asyncio.sleep(0.05)
        self.assertEqual(self.backend.search_max_active, 0)
        self.backend.release_add.set()
        add_response, search_response = await asyncio.gather(add, search)
        self.assertEqual(add_response.status_code, 200)
        self.assertEqual(search_response.status_code, 200)
        self.assertIn("pear", [row["content"] for row in search_response.json()["data"]])

    async def test_auth_health_and_conflict_semantics_unchanged(self):
        unauthorized = await self.client.post(
            "/search", json={"query": "mango", "user_id": "u1", "top_k": 100}
        )
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual((await self.add()).status_code, 200)
        conflict = await self.add(add_payload(content="pear"))
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json(), {"error": "request_id_payload_conflict"})
        health = await self.client.get("/health")
        self.assertEqual(health.json(), {"status": "ok", "version": "1.0.0"})


if __name__ == "__main__":
    unittest.main()
