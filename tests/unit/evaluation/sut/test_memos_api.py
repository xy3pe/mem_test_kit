from __future__ import annotations

import unittest

from template.evaluation.sut.memos_api import (
    MemOSAPI,
    MemOSAPIError,
    SchedulerTask,
    SchedulerWaitResult,
)


class _Transport:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def request_json(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class MemOSAPITests(unittest.TestCase):
    def test_add_and_search_payload_match_server_client_shape(self) -> None:
        transport = _Transport(
            [
                {"message": "Memory added successfully", "data": [{"id": "m1"}]},
                {
                    "message": "Search completed successfully",
                    "data": {
                        "text_mem": [{"memories": [{"id": "m1", "memory": "a fact"}]}]
                    },
                },
            ]
        )
        client = MemOSAPI("http://memos:8000", api_key="local", transport=transport)

        added = client.add(
            [{"role": "user", "content": "[user]: hello", "chat_time": "2023-05-08T00:00:00Z"}],
            "locomo_user",
            "locomo_conv_session_1",
            info={"session": "session_1", "seed_key": "conv_0/D1:1"},
            tags=["session_1"],
        )
        result = client.search(query="question", user_id="locomo_user", top_k=200)

        self.assertEqual(added, [{"id": "m1"}])
        add_call = transport.calls[0]
        self.assertEqual(add_call["url"], "http://memos:8000/product/add")
        self.assertEqual(
            add_call["payload"],
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "[user]: hello",
                        "chat_time": "2023-05-08T00:00:00Z",
                    }
                ],
                "user_id": "locomo_user",
                "writable_cube_ids": ["locomo_user"],
                "session_id": "locomo_conv_session_1",
                "info": {"session": "session_1", "seed_key": "conv_0/D1:1"},
                "custom_tags": ["session_1"],
            },
        )
        search_call = transport.calls[1]
        self.assertEqual(
            search_call["payload"]["readable_cube_ids"],
            ["locomo_user"],
        )
        self.assertEqual(search_call["payload"]["top_k"], 200)
        self.assertEqual(search_call["payload"]["mode"], "fast")
        self.assertIs(search_call["payload"]["rerank"], False)
        self.assertEqual(search_call["payload"]["include_preference"], True)
        self.assertEqual(search_call["payload"]["pref_top_k"], 6)
        self.assertEqual(result["text_mem"][0]["memories"][0]["memory"], "a fact")

    def test_empty_scheduler_history_is_not_idle(self) -> None:
        transport = _Transport([{"data": []}])
        client = MemOSAPI("http://memos:8000", transport=transport)

        with self.assertRaisesRegex(MemOSAPIError, "status is empty"):
            client.wait_for_scheduler(
                "user",
                timeout_seconds=1,
                minimum_tasks=1,
                task_visibility_timeout_seconds=0,
            )

    def test_failed_or_cancelled_tasks_fail_closed(self) -> None:
        for status in ("failed", "cancelled"):
            with self.subTest(status=status):
                transport = _Transport(
                    [{"data": [{"task_id": "task-1", "status": status}]}]
                )
                client = MemOSAPI("http://memos:8000", transport=transport)

                with self.assertRaisesRegex(MemOSAPIError, status):
                    client.wait_for_scheduler(
                        "user",
                        timeout_seconds=1,
                        minimum_tasks=1,
                    )

    def test_insufficient_task_history_fails_closed(self) -> None:
        transport = _Transport(
            [{"data": [{"task_id": "task-1", "status": "completed"}]}]
        )
        client = MemOSAPI("http://memos:8000", transport=transport)

        with self.assertRaisesRegex(MemOSAPIError, "1 completed tasks but expected 2"):
            client.wait_for_scheduler(
                "user",
                timeout_seconds=1,
                minimum_tasks=2,
                task_visibility_timeout_seconds=0,
            )

    def test_wait_returns_terminal_history_satisfying_minimum(self) -> None:
        transport = _Transport(
            [
                {
                    "data": [
                        {"task_id": "task-1", "status": "completed"},
                        {"task_id": "task-2", "status": "completed"},
                    ]
                }
            ]
        )
        client = MemOSAPI("http://memos:8000", transport=transport)

        result = client.wait_for_scheduler(
            "user",
            timeout_seconds=1,
            minimum_tasks=2,
        )

        self.assertIsInstance(result, SchedulerWaitResult)
        self.assertEqual(
            result.tasks,
            (
                SchedulerTask("task-1", "completed"),
                SchedulerTask("task-2", "completed"),
            ),
        )


if __name__ == "__main__":
    unittest.main()
