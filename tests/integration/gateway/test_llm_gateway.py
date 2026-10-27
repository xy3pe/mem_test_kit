import json
import tempfile
import threading
import unittest
from pathlib import Path

import httpx

from template.gateway.config import load_llm_config
from template.gateway.llm_gateway import LLMGatewayRuntime, create_server
from tests.integration.gateway.support import FakeUpstream


def config(revision: int = 1, keys: tuple[str, ...] = ("key-a", "key-b")) -> dict:
    return {
        "schema_version": 1,
        "revision": revision,
        "api_keys": list(keys),
        "max_upstream_concurrency": 20,
        "max_inflight_per_key": 10,
        "rpm_limit": 60,
        "rate_limit_cooldown_seconds": 60,
        "quota_reset_time": "00:00",
        "quota_reset_timezone": "Asia/Shanghai",
        "quota_fallback_probe_interval_seconds": 3600,
        "cache_mode": "bypass",
        "cache_path": "/tmp/mem2-test-cache.sqlite3",
        "cache_reader_connections": 2,
        "cache_writer_queue_size": 2048,
        "cache_zlib_level": 3,
        "cache_busy_timeout_ms": 5000,
        "cache_write_wait_seconds": 5,
    }


class LLMGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "llm-gateway.json"
        self.config_path.write_text(json.dumps(config()), encoding="utf-8")
        self.probe = self.root / "quota-probe.json"
        self.probe.write_text(
            json.dumps({"model": "test", "messages": [{"role": "user", "content": "ok"}]}),
            encoding="utf-8",
        )
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.runtime = LLMGatewayRuntime(
            upstream_url=self.upstream.url,
            local_tokens=["mem2-extract", "mem2-qa"],
            config_path=self.config_path,
            state_file=self.root / "state.json",
            audit_jsonl=self.root / "audit.jsonl",
            loader=load_llm_config,
            default_timeout_seconds=5,
            quota_probe_payload_file=self.probe,
            watcher_interval_seconds=0.02,
        )
        self.server = create_server(self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def _close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.close()

    def post(self, payload: bytes, token: str = "mem2-extract") -> httpx.Response:
        return httpx.post(
            f"{self.url}/v1/chat/completions",
            content=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Mem2-Correlation-Id": "corr",
                "X-Mem2-Cache-Profile": "extract-v1",
                "X-Mem2-Request-Timeout-Ms": "5000",
            },
            timeout=6,
        )

    def test_forwards_payload_bytes_once_without_rewriting(self) -> None:
        response_body = b'{"choices":[{"message":{"content":"ok"}}],"usage":{"total_tokens":3}}'
        self.upstream.reply(200, raw_body=response_body)
        payload = b'{"model":"final-model","messages":[{"role":"user","content":"x"}],"reasoning_effort":"high"}'
        response = self.post(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, response_body)
        self.assertEqual(response.headers["X-Mem2-Cache-Status"], "bypass")
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.upstream.requests[0]["body"], payload)
        self.assertEqual(self.upstream.requests[0]["headers"]["Authorization"], "Bearer key-a")
        self.assertEqual(self.runtime.snapshot()["upstream_requests"], 1)

    def test_regular_429_cools_and_quota_429_disables_key(self) -> None:
        self.upstream.reply(429, {"error": {"message": "rate limited"}})
        rate_response = self.post(b'{"messages":[]}')
        self.assertEqual(rate_response.status_code, 429)
        self.assertEqual(self.runtime.pool.snapshot()["cooling"], 1)

        self.upstream.reply(429, {"error": {"message": "budget has been exceeded"}})
        quota_response = self.post(b'{"messages":[]}')
        self.assertEqual(quota_response.status_code, 429)
        self.assertEqual(self.runtime.pool.snapshot()["quota_exceeded"], 1)
        self.assertEqual(self.runtime.snapshot()["rotation"]["quota"], 1)
        events = [
            json.loads(line)["event"]
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("upstream_key_rate_limited", events)
        self.assertIn("upstream_key_quota_exceeded", events)

    def test_auth_failure_exhausts_key_and_is_transparent(self) -> None:
        body = b'{"error":{"code":"invalid_api_key"}}'
        self.upstream.reply(401, raw_body=body)
        response = self.post(b'{"messages":[]}')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.content, body)
        self.assertEqual(self.runtime.pool.snapshot()["exhausted"], 1)
        self.assertEqual(self.runtime.snapshot()["rotation"]["auth"], 1)
        events = [
            json.loads(line)["event"]
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("upstream_key_auth_failure", events)

    def test_health_is_public_and_metrics_requires_local_token(self) -> None:
        health = httpx.get(f"{self.url}/health", timeout=2)
        self.assertEqual(health.status_code, 200)
        unauthorized = httpx.get(f"{self.url}/metrics", timeout=2)
        self.assertEqual(unauthorized.status_code, 401)
        metrics = httpx.get(
            f"{self.url}/metrics",
            headers={"Authorization": "Bearer mem2-qa"},
            timeout=2,
        )
        self.assertEqual(metrics.status_code, 200)
        self.assertEqual(metrics.json()["provider"], "llm")
        self.assertEqual(metrics.json()["cache_hits"], 0)

    def test_invalid_timeout_is_rejected_before_upstream(self) -> None:
        response = httpx.post(
            f"{self.url}/v1/chat/completions",
            content=b'{"messages":[]}',
            headers={
                "Authorization": "Bearer mem2-extract",
                "Content-Type": "application/json",
                "X-Mem2-Request-Timeout-Ms": "not-a-number",
            },
            timeout=2,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_request_timeout")
        self.assertEqual(self.upstream.requests, [])

    def test_transport_failure_is_not_retried(self) -> None:
        calls = 0

        def fail(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("connection refused", request=request)

        self.runtime.client.close()
        self.runtime.client = httpx.Client(transport=httpx.MockTransport(fail))
        response = self.post(b'{"messages":[]}')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"]["code"], "upstream_transport_error")
        self.assertEqual(calls, 1)
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual(self.runtime.snapshot()["upstream_requests"], 1)

    def test_quota_probe_success_restores_key(self) -> None:
        lease = self.runtime.pool.acquire(
            max_inflight_per_key=10,
            timeout_seconds=0.1,
        )
        self.runtime.pool.mark_quota_exceeded(lease.record, 0.0)
        lease.release()
        due = self.runtime.pool.due_quota_keys()
        self.assertEqual(len(due), 1)
        probe_lease = self.runtime.pool.acquire_quota_probe(due[0])
        self.assertIsNotNone(probe_lease)
        try:
            self.upstream.reply(200, {"choices": [{"message": {"content": "OK"}}]})
            self.runtime._probe_key(due[0])
        finally:
            probe_lease.release()
        self.assertEqual(self.runtime.pool.snapshot()["active"], 2)
        self.assertEqual(self.runtime.snapshot()["probe"]["successes"], 1)


if __name__ == "__main__":
    unittest.main()
