from __future__ import annotations

import asyncio
import os
import time
import unittest
from typing import Any, Callable

import httpx

API_URL = os.environ.get("COMPETITION_E2E_API_URL", "http://api:8000").rstrip("/")
MOCK_URL = os.environ.get(
    "COMPETITION_E2E_MOCK_URL", "http://mock-upstream:18080"
).rstrip("/")
STATE_URL = os.environ.get(
    "COMPETITION_E2E_STATE_URL", "http://state-control:18082"
).rstrip("/")
API_KEY = os.environ.get("COMPETITION_E2E_API_KEY", "e2e-commercial-memory-key")
KIND = os.environ.get("COMPETITION_E2E_KIND", "commercial")
EXPECTED_LLM_MODEL = os.environ.get(
    "COMPETITION_E2E_EXPECTED_LLM_MODEL",
    "qwen3.8-max-0902" if KIND == "commercial" else "gpt-4o-mini",
)


class CompetitionSearchConcurrencyE2E(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = httpx.AsyncClient(timeout=120.0)
        self.run_id = f"phase20-{time.time_ns()}"
        await self._wait_for(
            self._healthy,
            timeout=30,
            message=f"API did not become healthy: {API_URL}",
        )
        self.assertEqual((await self._mock_control(reset=True)).status_code, 200)
        self.assertEqual(
            (await self.client.post(f"{STATE_URL}/diagnostics/reset")).status_code,
            200,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()

    async def _healthy(self) -> bool:
        response = await self.client.get(f"{API_URL}/health")
        return response.status_code == 200 and response.json() == {
            "status": "ok",
            "version": "1.0.0",
        }

    async def _wait_for(
        self,
        predicate: Callable[[], Any],
        *,
        timeout: float,
        message: str,
    ) -> Any:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                value = await predicate()
                if value:
                    return value
            except Exception as exc:
                last_error = exc
            await asyncio.sleep(0.1)
        self.fail(f"{message}; last_error={last_error!r}")

    async def _mock_control(self, **payload: Any) -> httpx.Response:
        return await self.client.post(f"{MOCK_URL}/control", json=payload)

    async def _stats(self) -> dict[str, Any]:
        response = await self.client.get(f"{MOCK_URL}/stats")
        response.raise_for_status()
        return response.json()

    async def _state_summary(self) -> dict[str, Any]:
        response = await self.client.get(f"{STATE_URL}/summary")
        response.raise_for_status()
        return response.json()

    async def _diagnostics(self) -> dict[str, Any]:
        response = await self.client.get(f"{STATE_URL}/diagnostics/summary")
        response.raise_for_status()
        return response.json()

    async def _add(
        self,
        user_id: str,
        content: str,
        *,
        suffix: str,
        session_id: str | None = None,
    ) -> httpx.Response:
        request_id = f"{self.run_id}:add:{suffix}"
        session = session_id or f"{self.run_id}:session:{suffix}"
        response = await self.client.post(
            f"{API_URL}/add",
            headers={"Authorization": f"Bearer {API_KEY}"},
            json={
                "request_id": request_id,
                "user_id": user_id,
                "session_id": session,
                "messages": [
                    {
                        "role": "user",
                        "timestamp": 1704067200000,
                        "content": content,
                    }
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "success": True,
                "request_id": request_id,
                "user_id": user_id,
                "session_id": session,
            },
        )
        return response

    async def _search(
        self, user_id: str, query: str, *, top_k: int = 100
    ) -> httpx.Response:
        return await self.client.post(
            f"{API_URL}/search",
            headers={"Authorization": f"Bearer {API_KEY}"},
            json={
                "query": query,
                "options": ["A. Longjing tea", "B. Jasmine tea"],
                "user_id": user_id,
                "top_k": top_k,
            },
        )

    async def test_full_chain_search_concurrency_and_ordering(self) -> None:
        user_one = f"{self.run_id}:u1"
        user_two = f"{self.run_id}:u2"
        user_three = f"{self.run_id}:u3"

        await self._add(
            user_one,
            "Mia lives in Hangzhou and prefers Longjing tea.",
            suffix="u1-initial",
        )
        await self._add(
            user_two,
            "Noah lives in Chengdu and prefers jasmine tea.",
            suffix="u2-initial",
        )

        first = await self._search(user_one, "Where does Mia live and what tea?")
        second = await self._search(user_two, "Where does Noah live and what tea?")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertTrue(first.json()["data"])
        self.assertTrue(second.json()["data"])
        first_contents = " ".join(row["content"] for row in first.json()["data"])
        second_contents = " ".join(row["content"] for row in second.json()["data"])
        self.assertIn("Hangzhou", first_contents)
        self.assertIn("Chengdu", second_contents)
        self.assertNotIn("Noah", first_contents)
        self.assertNotIn("Mia", second_contents)

        self.assertEqual(
            (
                await self._mock_control(
                    reset=True, hold_embedding=24
                )
            ).status_code,
            200,
        )
        concurrent = [
            asyncio.create_task(
                self._search(user_one, "Where does Mia live?")
            )
            for _ in range(24)
        ]
        try:
            await self._wait_for(
                lambda: self._held_count("embedding", 16),
                timeout=30,
                message="Fewer than 16 same-user Searches reached Embedding together",
            )
        finally:
            self.assertEqual(
                (await self._mock_control(release=True)).status_code,
                200,
            )
        concurrent = await asyncio.gather(*concurrent)
        self.assertTrue(
            all(response.status_code == 200 for response in concurrent),
            [response.text for response in concurrent if response.status_code != 200],
        )
        concurrency_stats = await self._stats()
        self.assertGreaterEqual(
            concurrency_stats["max_concurrency"].get("embedding", 0), 16
        )

        self.assertEqual(
            (
                await self._mock_control(
                    reset=True, hold_embedding=1
                )
            ).status_code,
            200,
        )
        active_search = asyncio.create_task(
            self._search(user_one, "Which tea does Mia prefer?")
        )
        await self._wait_for(
            lambda: self._held("embedding"),
            timeout=30,
            message="Search did not reach the held embedding request",
        )
        active_add = asyncio.create_task(
            self._add(
                user_one,
                "Mia now also enjoys osmanthus tea.",
                suffix="u1-during-search",
            )
        )
        await asyncio.sleep(0.4)
        self.assertFalse(active_add.done())
        self.assertEqual((await self._stats())["held"].get("llm", 0), 0)
        self.assertEqual(
            (
                await self._mock_control(release=True, hold_llm=1)
            ).status_code,
            200,
        )
        search_response = await active_search
        self.assertEqual(search_response.status_code, 200, search_response.text)
        await self._wait_for(
            lambda: self._held("llm"),
            timeout=30,
            message="Add did not enter the LLM after Search completed",
        )
        self.assertEqual((await self._mock_control(release=True)).status_code, 200)
        await active_add

        self.assertEqual(
            (await self._mock_control(reset=True, hold_llm=1)).status_code,
            200,
        )
        queued_add = asyncio.create_task(
            self._add(
                user_one,
                "Mia adopted a cat named Mochi.",
                suffix="u1-before-search",
            )
        )
        await self._wait_for(
            lambda: self._held("llm"),
            timeout=30,
            message="Add did not reach the held LLM request",
        )
        later_search = asyncio.create_task(self._search(user_one, "What is Mochi?"))
        await asyncio.sleep(0.4)
        self.assertFalse(later_search.done())
        self.assertEqual((await self._mock_control(release=True)).status_code, 200)
        await queued_add
        later_response = await later_search
        self.assertEqual(later_response.status_code, 200, later_response.text)
        later_contents = " ".join(
            row["content"] for row in later_response.json()["data"]
        )
        self.assertIn("Mochi", later_contents)

        await self._add(
            user_three,
            "Avery keeps a red bicycle in Suzhou.",
            suffix="u3-initial",
        )
        dirty = await self.client.post(
            f"{STATE_URL}/dirty", json={"user_id": user_three}
        )
        self.assertEqual(dirty.status_code, 200, dirty.text)
        self.assertEqual(
            (await self.client.post(f"{STATE_URL}/diagnostics/reset")).status_code,
            200,
        )
        self.assertEqual((await self._mock_control(reset=True)).status_code, 200)
        rebuilt = await asyncio.gather(
            *[
                self._search(user_three, "Where is Avery's red bicycle?")
                for _ in range(16)
            ]
        )
        self.assertTrue(all(response.status_code == 200 for response in rebuilt))
        self.assertTrue(all(response.json()["data"] for response in rebuilt))
        diagnostics = await self._diagnostics()
        self.assertGreater(
            diagnostics["llm_chat_starts_input_count_1"],
            0,
            diagnostics,
        )
        self.assertLessEqual(
            diagnostics["llm_chat_starts_input_count_1"],
            4,
            diagnostics,
        )
        summary = await self._state_summary()
        dirty_user = next(
            row for row in summary["users"] if row["user_id"] == user_three
        )
        self.assertEqual(dirty_user["dirty"], 0)

        self.assertEqual((await self._mock_control(reset=True)).status_code, 200)
        commercial_search = await self._search(user_one, "Where does Mia live?")
        self.assertEqual(commercial_search.status_code, 200, commercial_search.text)
        rewrite_stats = await self._stats()
        if KIND == "commercial":
            self.assertEqual(rewrite_stats["query_rewrites"], 0)
        else:
            self.assertGreaterEqual(rewrite_stats["query_rewrites"], 1)
            self.assertTrue(
                any(
                    "e2e rewritten search phrase" in value
                    for value in rewrite_stats["embedding_inputs"]
                ),
                rewrite_stats,
            )

            self.assertEqual(
                (
                    await self._mock_control(
                        reset=True, rewrite_failures_remaining=1
                    )
                ).status_code,
                200,
            )
            fallback = await self._search(user_one, "What tea does Mia like?")
            self.assertEqual(fallback.status_code, 200, fallback.text)
            fallback_stats = await self._stats()
            self.assertEqual(fallback_stats["query_rewrite_failures"], 1)
            self.assertTrue(
                any(
                    "What tea does Mia like?" in value
                    for value in fallback_stats["embedding_inputs"]
                ),
                fallback_stats,
            )

        user_four = f"{self.run_id}:u4"
        self.assertEqual((await self._mock_control(reset=True)).status_code, 200)
        await self._add(
            user_four,
            "Riley keeps a green kayak in Dalian.",
            suffix="u4-final",
        )
        final_search = await self._search(user_four, "What does Riley keep?")
        self.assertEqual(final_search.status_code, 200, final_search.text)
        final_stats = await self._stats()
        for kind in ("llm", "embedding", "rerank"):
            self.assertGreater(final_stats["requests"].get(kind, 0), 0, final_stats)
            self.assertEqual(final_stats["failures"].get(kind, 0), 0, final_stats)
        self.assertIn(EXPECTED_LLM_MODEL, final_stats["models"])
        self.assertTrue((await self._healthy()))

    async def _held(self, kind: str) -> bool:
        return (await self._stats())["held"].get(kind, 0) >= 1

    async def _held_count(self, kind: str, minimum: int) -> bool:
        return (await self._stats())["held"].get(kind, 0) >= minimum


if __name__ == "__main__":
    unittest.main()
