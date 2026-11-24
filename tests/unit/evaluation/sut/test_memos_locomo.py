from __future__ import annotations

import unittest

from datetime import datetime, timezone
from types import SimpleNamespace

from template.evaluation.sut.memos_api import (
    MemOSAPIError,
    SchedulerTask,
    SchedulerWaitResult,
)
from template.evaluation.sut.memos_locomo import MemOSLoCoMoBridge


class _FakeMemOSAPI:
    def __init__(self) -> None:
        self.adds: list[dict[str, object]] = []
        self.searches: list[dict[str, object]] = []
        self.waits: list[dict[str, object]] = []

    def add(self, messages, user_id, session_id, *, batch_size, info=None, tags=None):
        self.adds.append(
            {
                "messages": messages,
                "user_id": user_id,
                "session_id": session_id,
                "batch_size": batch_size,
                "info": info,
                "tags": tags,
            }
        )
        return [{"id": f"memory-{len(self.adds)}"}]

    def wait_for_scheduler(self, user_id, **kwargs):
        self.waits.append({"user_id": user_id, **kwargs})
        count = len(self.adds)
        return SchedulerWaitResult(
            user_id=user_id,
            tasks=tuple(
                SchedulerTask(f"task-{index}", "completed")
                for index in range(count)
            ),
            waited_seconds=0.1,
        )

    def search(self, **kwargs):
        self.searches.append(kwargs)
        return {
            "text_mem": [
                {
                    "memories": [
                        {
                            "id": "memory-1",
                            "memory": "Alice likes tea.",
                            "metadata": {
                                "relativity": 0.87,
                                "sources": [
                                    {
                                        "chat_time": "2023-05-08T00:00:01+00:00",
                                    }
                                ],
                            },
                        }
                    ]
                }
            ],
            "pref_string": "",
        }


class MemOSLoCoMoBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = _FakeMemOSAPI()
        self.bridge = MemOSLoCoMoBridge(api=self.api, scope_tag="trial-1")
        self.scope = SimpleNamespace(user="conv_0")
        self.context = SimpleNamespace(scope=self.scope)

    def test_add_maps_scope_and_passes_role_and_chat_time(self) -> None:
        occurred_at = datetime(2023, 5, 8, 0, 0, 1, tzinfo=timezone.utc)

        self.bridge.add(
            "[assistant]: I prefer tea.",
            self.scope,
            tags=["session_1"],
            system_metadata={"session": "session_1"},
            occurred_at=occurred_at,
        )

        call = self.api.adds[0]
        self.assertEqual(call["user_id"], "locomo_exp_user_0_trial-1")
        self.assertEqual(call["session_id"], "locomo_session_1")
        self.assertEqual(
            call["messages"],
            [
                {
                    "role": "assistant",
                    "content": "[assistant]: I prefer tea.",
                    "chat_time": occurred_at.isoformat(),
                }
            ],
        )
        self.assertEqual(call["tags"], ["session_1"])
        self.assertEqual(call["info"], {"session": "session_1"})

    def test_search_uses_context_scope_waits_once_and_inspect_returns_datetime(self) -> None:
        self.bridge.add(
            "[user]: I like tea.",
            self.scope,
            system_metadata={"session": "session_1"},
        )

        first = self.bridge.search("What does Alice like?", self.context, top_k=200)
        second = self.bridge.search("Again?", self.context, top_k=200)

        self.assertEqual(len(self.api.waits), 1)
        self.assertEqual(self.api.waits[0]["minimum_tasks"], 1)
        self.assertEqual(self.api.waits[0]["user_id"], "locomo_exp_user_0_trial-1")
        self.assertEqual(self.api.searches[0]["top_k"], 200)
        self.assertEqual(first.items[0].content, "Alice likes tea.")
        self.assertEqual(first.items[0].score, 0.87)
        self.assertEqual(second.items[0].unit_id, "memory-1")

        units = self.bridge.inspect(["memory-1"], self.scope)
        self.assertEqual(units[0].id, "memory-1")
        self.assertIsInstance(units[0].temporal.t_message, datetime)
        self.assertEqual(
            units[0].temporal.t_message,
            datetime(2023, 5, 8, 0, 0, 1, tzinfo=timezone.utc),
        )
        snapshot = self.bridge.snapshot()
        user = snapshot["users"]["locomo_exp_user_0_trial-1"]
        self.assertEqual(user["inspect_calls"], 1)
        self.assertEqual(user["add_enqueue_latency"]["sample_count"], 1)
        self.assertEqual(user["scheduler_wait_latency"]["sample_count"], 1)
        self.assertEqual(user["search_latency"]["sample_count"], 2)
        self.assertEqual(user["search_result_count"]["p50"], 1)
        self.assertEqual(
            snapshot["latency_summary"]["search"]["sample_count"], 2
        )
        self.assertGreaterEqual(first.trajectory[0].cost_ms, 0.0)

    def test_add_after_search_requires_another_completion_barrier(self) -> None:
        self.bridge.add("[user]: one", self.scope)
        self.bridge.search("q1", self.context)
        self.bridge.add("[assistant]: two", self.scope)
        self.bridge.search("q2", self.context)

        self.assertEqual(len(self.api.waits), 2)
        self.assertEqual(self.api.waits[1]["minimum_tasks"], 2)

    def test_search_without_add_fails_closed(self) -> None:
        with self.assertRaisesRegex(MemOSAPIError, "no submitted add calls"):
            self.bridge.search("q", self.context)

    def test_preexisting_scope_allows_search_without_add(self) -> None:
        bridge = MemOSLoCoMoBridge(
            api=self.api,
            scope_tag="trial-1",
            allow_preexisting=True,
        )

        result = bridge.search("q", self.context, top_k=200)
        self.assertEqual(result.items[0].unit_id, "memory-1")
        self.assertTrue(bridge.snapshot()["allow_preexisting"])

    def test_search_requires_context_scope(self) -> None:
        self.bridge.add("[user]: one", self.scope)
        with self.assertRaisesRegex(ValueError, "scope"):
            self.bridge.search("q", SimpleNamespace())


if __name__ == "__main__":
    unittest.main()
