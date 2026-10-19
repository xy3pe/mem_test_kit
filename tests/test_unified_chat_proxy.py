import argparse
import importlib.util
import tempfile
import threading
import time
import unittest
import sys
from pathlib import Path
from urllib.request import Request, urlopen
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "template/runtime_tools/unified_chat_proxy.py"
sys.path.insert(0, str(MODULE_PATH.parent))
spec = importlib.util.spec_from_file_location("unified_chat_proxy", MODULE_PATH)
unified_chat_proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(unified_chat_proxy)


class UnifiedChatProxyTests(unittest.TestCase):
    def setUp(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name)
        cls.config = cls.root / "runtime.json"
        cls.config.write_text(
            """
            {
              "schema_version": 1,
              "revision": 1,
              "llm": {
                "api_keys": ["key-0", "key-1"],
                "max_upstream_concurrency": 32,
                "rate_limit_cooldown_seconds": 60
              },
              "embedding": {
                "api_keys": ["embed-0"],
                "max_upstream_concurrency": 128,
                "rpm_limit": 2000,
                "tpm_limit": 500000
              }
            }
            """
        )
        cls.args = argparse.Namespace(
            upstream_base_url="http://unused.invalid/v1",
            upstream_model="test-model",
            extract_reasoning_effort="low",
            answer_judge_reasoning_effort="high",
            token_limit_enabled="false",
            max_output_tokens=16384,
            timeout=5,
            transient_retry_max_attempts=1,
            transient_retry_base_seconds=0,
            transient_retry_max_seconds=0,
            transient_retry_max_elapsed_seconds=0,
            runtime_config=str(cls.config),
            state_file=str(cls.root / "state.json"),
            audit_jsonl=str(cls.root / "audit.jsonl"),
        )
        cls.state = unified_chat_proxy.ChatProxyState(cls.args)
        cls.server = unified_chat_proxy.ChatProxyServer(
            ("127.0.0.1", 0), unified_chat_proxy.ChatProxyHandler
        )
        cls.server.state = cls.state
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    def tearDown(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.state.stop_event.set()
        cls.state.watcher_thread.join(timeout=2)
        cls.state.probe_thread.join(timeout=2)
        cls.directory.cleanup()

    def test_token_limits_are_removed_for_all_channels(self):
        for token, reasoning in (
            ("mem2-extract", "low"),
            ("mem2-qa", "high"),
        ):
            payload = self.state.prepare_payload(
                {
                    "messages": [{"role": "user", "content": "x"}],
                    "max_tokens": 256,
                    "max_completion_tokens": 256,
                },
                token,
            )
            self.assertNotIn("max_tokens", payload)
            self.assertNotIn("max_completion_tokens", payload)
            self.assertEqual(payload["reasoning_effort"], reasoning)
            self.assertEqual(payload["model"], "test-model")

    def test_quota_marker_is_distinguished_from_rate_limit(self):
        self.assertTrue(
            unified_chat_proxy.is_quota_exceeded(
                429, '{"error":{"code":"budget_exceeded"}}'
            )
        )
        self.assertTrue(
            unified_chat_proxy.is_quota_exceeded(
                429, '{"error":{"message":"Budget has been exceeded"}}'
            )
        )
        self.assertFalse(
            unified_chat_proxy.is_quota_exceeded(429, '{"error":{"message":"rate"}}')
        )
        self.assertFalse(unified_chat_proxy.is_quota_exceeded(402, "budget_exceeded"))

    def test_rate_limit_moves_key_to_cooling(self):
        lease = self.state.pool.acquire()
        self.state.pool.mark_rate_limited(lease.record, 60)
        lease.release()
        self.assertEqual(self.state.snapshot()["key_pool"]["cooling"], 1)
        self.assertEqual(self.state.snapshot()["key_pool"]["active"], 1)

    def test_auth_failure_moves_key_to_exhausted(self):
        lease = self.state.pool.acquire()
        self.state.pool.mark_exhausted(lease.record)
        lease.release()
        self.assertEqual(self.state.snapshot()["key_pool"]["exhausted"], 1)

    def test_post_dispatches_and_releases_queue_slot(self):
        response = unified_chat_proxy.httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions",
            data=b'{"messages": [{"role": "user", "content": "test"}]}',
            headers={
                "Authorization": "Bearer mem2-qa",
                "Content-Type": "application/json",
            },
        )
        with patch.object(unified_chat_proxy.httpx, "post", return_value=response) as post:
            with urlopen(request, timeout=5) as result:
                self.assertEqual(result.status, 200)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["json"]["reasoning_effort"], "high")
        deadline = time.monotonic() + 1
        while self.state.queue_semaphore._value != 256:
            if time.monotonic() >= deadline:
                self.fail("queue semaphore was not released")
            time.sleep(0.01)

    def test_metrics_reset_preserves_key_state(self):
        lease = self.state.pool.acquire()
        self.state.pool.mark_exhausted(lease.record)
        lease.release()
        self.state.logical_requests = 2
        self.state.categories["answer"]["requests"] = 2
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}/metrics/reset",
            data=b"",
            headers={"Authorization": "Bearer mem2-qa"},
            method="POST",
        )
        with urlopen(request, timeout=5) as result:
            self.assertEqual(result.status, 200)
        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["logical_requests"], 0)
        self.assertEqual(snapshot["categories"], {})
        self.assertEqual(snapshot["key_pool"]["exhausted"], 1)


if __name__ == "__main__":
    unittest.main()
