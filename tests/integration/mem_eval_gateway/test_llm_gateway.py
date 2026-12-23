"""Integration tests for LLMGatewayRuntime routing, cooldown lifecycle, and probes."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import httpx

from mem_eval_gateway.config import load_llm_config
from mem_eval_gateway.llm_gateway import LLMGatewayRuntime, create_server
from mem_eval_gateway.runtime import GatewayRuntimeSettings
from tests.integration.mem_eval_gateway.support import FakeUpstream


def config(
    revision: int = 1,
    keys: tuple[str, ...] = ("key-a", "key-b"),
    upstream_url: str = "http://127.0.0.1:1/v1/chat/completions",
    request_timeout_seconds: float = 60,
) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "revision": revision,
        "model_routes": {"GLM-5.2": "glm-5.2"},
        "upstreams": [
            {
                "id": "primary",
                "url": upstream_url,
                "model": "GLM-5.2",
                "canonical_model_id": "glm-5.2",
                "request_timeout_seconds": request_timeout_seconds,
            }
        ],
        "credentials": [
            {
                "id": f"key-{index}",
                "api_key": key,
                "upstream_id": "primary",
                "max_inflight": 10,
            }
            for index, key in enumerate(keys, start=1)
        ],
        "max_upstream_concurrency": 20,
        "rpm_limit": 60,
        "rate_limit_cooldown_seconds": 60,
        "request_timeout_seconds": request_timeout_seconds,
        "quota_reset_time": "00:00",
        "quota_reset_timezone": "Asia/Shanghai",
        "quota_fallback_probe_interval_seconds": 3600,
        "cache_mode": "bypass",
        "cache_path": "/tmp/mem-eval-test-cache.sqlite3",
        "cache_reader_connections": 2,
        "cache_writer_queue_size": 2048,
        "cache_zlib_level": 3,
        "cache_busy_timeout_ms": 5000,
        "cache_write_wait_seconds": 5,
    }


def payload(model: str = "GLM-5.2") -> bytes:
    return json.dumps({"model": model, "messages": [{"role": "user", "content": "hello"}]}).encode()


class LLMGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.config_path = self.root / "llm-gateway.json"
        self.config_path.write_text(
            json.dumps(config(upstream_url=f"{self.upstream.url}/chat/completions")),
            encoding="utf-8",
        )
        self.probe = self.root / "quota-probe.json"
        self.probe.write_text(
            json.dumps({"model": "test", "messages": [{"role": "user", "content": "ok"}]}),
            encoding="utf-8",
        )
        self.runtime = LLMGatewayRuntime(
            GatewayRuntimeSettings(
                local_tokens=["mem-eval-extract", "mem-eval-qa"],
                config_path=self.config_path,
                state_file=self.root / "state.json",
                audit_jsonl=self.root / "audit.jsonl",
                loader=load_llm_config,
                default_timeout_seconds=5,
                quota_probe_payload_file=self.probe,
                watcher_interval_seconds=0.02,
            )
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

    def post(self, body_bytes: bytes, token: str = "mem-eval-extract") -> httpx.Response:
        return httpx.post(
            f"{self.url}/v1/chat/completions",
            content=body_bytes,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-MemEval-Correlation-Id": "corr",
                "X-MemEval-Cache-Profile": "exact-chat-v1",
                "X-MemEval-Stage": "extract",
                "X-MemEval-Request-Timeout-Ms": "5000",
            },
            timeout=6,
        )

    def test_forwards_one_upstream_request_and_preserves_semantics(self) -> None:
        response_body = b'{"choices":[{"message":{"content":"ok"}}],"usage":{"total_tokens":3}}'
        self.upstream.reply(200, raw_body=response_body)
        raw_payload = (
            b'{"model":"GLM-5.2","messages":[{"role":"user","content":"x"}],'
            b'"extra_body":{"thinking":{"type":"disabled"}}}'
        )
        response = self.post(raw_payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, response_body)
        self.assertEqual(response.headers["X-MemEval-Cache-Status"], "bypass")
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(json.loads(self.upstream.requests[0]["body"]), json.loads(raw_payload))
        self.assertEqual(self.upstream.requests[0]["headers"]["Authorization"], "Bearer key-a")
        self.assertEqual(self.runtime.snapshot()["upstream_requests"], 1)
        audit = [
            json.loads(line)
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        request_row = next(row for row in audit if row["event"] == "proxy_request")
        self.assertEqual(request_row["stage"], "extract")
        self.assertEqual(request_row["usage"]["total_tokens"], 3)

    def test_config_request_timeout_caps_longer_header_budget(self) -> None:
        raw = config(
            revision=2,
            upstream_url=f"{self.upstream.url}/chat/completions",
            request_timeout_seconds=0.35,
        )
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        self.runtime.apply_config(load_llm_config(self.config_path))
        self.upstream.reply(
            200,
            {"choices": [{"message": {"content": "late"}}]},
            delay_seconds=1.5,
        )
        started = time.monotonic()
        response = self.post(payload())
        elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 504)
        self.assertLess(elapsed, 1.2)
        snapshot = self.runtime.snapshot()
        self.assertEqual(snapshot["concurrency"]["active"], 0)
        self.assertEqual(snapshot["concurrency"]["queued"], 0)
        assert self.runtime.pool is not None
        self.assertEqual(self.runtime.pool.snapshot()["cooling"], 1)

    def test_unknown_model_is_rejected_before_upstream(self) -> None:
        response = self.post(payload("unknown-model"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "model_alias_not_found")
        self.assertEqual(self.upstream.requests, [])

    def test_keys_use_their_bound_upstream_urls(self) -> None:
        secondary = FakeUpstream()
        secondary.start()
        self.addCleanup(secondary.close)
        self.upstream.reply(200, {"choices": [{"message": {"content": "a"}}]})
        secondary.reply(200, {"choices": [{"message": {"content": "b"}}]})
        raw = config(revision=2, upstream_url=f"{self.upstream.url}/chat/completions")
        raw["model_routes"]["Qwen3.8-Flash"] = "qwen3.8-flash"
        raw["upstreams"].append(
            {
                "id": "secondary",
                "url": f"{secondary.url}/chat/completions",
                "model": "Qwen3.8-Flash",
                "canonical_model_id": "qwen3.8-flash",
                "request_timeout_seconds": 60,
            }
        )
        raw["credentials"] = [
            {
                "id": "primary-a",
                "api_key": "key-a",
                "upstream_id": "primary",
                "max_inflight": 10,
            },
            {
                "id": "secondary-b",
                "api_key": "key-b",
                "upstream_id": "secondary",
                "max_inflight": 10,
            },
        ]
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        self.runtime.apply_config(load_llm_config(self.config_path))

        first = self.post(payload())
        second = self.post(payload("Qwen3.8-Flash"))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(len(secondary.requests), 1)
        self.assertEqual(self.upstream.requests[0]["headers"]["Authorization"], "Bearer key-a")
        self.assertEqual(secondary.requests[0]["headers"]["Authorization"], "Bearer key-b")

    def test_model_route_rewrites_each_selected_provider_model(self) -> None:
        secondary = FakeUpstream()
        secondary.start()
        self.addCleanup(secondary.close)
        self.upstream.reply(200, {"choices": [{"message": {"content": "a"}}]})
        secondary.reply(200, {"choices": [{"message": {"content": "b"}}]})
        raw = config(revision=2, upstream_url=f"{self.upstream.url}/chat/completions")
        raw["model_routes"]["Qwen3.8-Flash"] = "qwen3.8-flash"
        raw["upstreams"][0]["model"] = "provider-a"
        raw["upstreams"].append(
            {
                "id": "secondary",
                "url": f"{secondary.url}/chat/completions",
                "model": "provider-b",
                "canonical_model_id": "qwen3.8-flash",
                "request_timeout_seconds": 900,
            }
        )
        raw["credentials"] = [
            {
                "id": "primary-a",
                "api_key": "key-a",
                "upstream_id": "primary",
                "max_inflight": 10,
            },
            {
                "id": "secondary-b",
                "api_key": "key-b",
                "upstream_id": "secondary",
                "max_inflight": 10,
            },
        ]
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        self.runtime.apply_config(load_llm_config(self.config_path))

        first = self.post(payload())
        second = self.post(payload("Qwen3.8-Flash"))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(json.loads(self.upstream.requests[0]["body"])["model"], "provider-a")
        self.assertEqual(json.loads(secondary.requests[0]["body"])["model"], "provider-b")

    def test_quota_marker_429_only_cools_key(self) -> None:
        self.upstream.reply(429, {"error": {"message": "budget has been exceeded"}})
        response = self.post(payload())
        self.assertEqual(response.status_code, 429)
        assert self.runtime.pool is not None
        snapshot = self.runtime.pool.snapshot()
        self.assertEqual(snapshot["cooling"], 1)
        self.assertEqual(snapshot["quota_exceeded"], 0)
        self.assertEqual(snapshot["exhausted"], 0)
        rotations = self.runtime.snapshot()["rotation"]
        self.assertEqual(rotations["rate_limit"], 1)
        self.assertEqual(rotations["quota"], 0)

        events = [
            json.loads(line)["event"]
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("upstream_key_rate_limited", events)
        self.assertNotIn("upstream_key_quota_exceeded", events)

    def test_auth_failure_cools_key_and_is_transparent(self) -> None:
        body = b'{"error":{"code":"invalid_api_key"}}'
        self.upstream.reply(401, raw_body=body)
        response = self.post(payload())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.content, body)
        assert self.runtime.pool is not None
        self.assertEqual(self.runtime.pool.snapshot()["cooling"], 1)
        self.assertEqual(self.runtime.pool.snapshot()["exhausted"], 0)
        self.assertEqual(self.runtime.snapshot()["rotation"]["auth"], 1)
        events = [
            json.loads(line)["event"]
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("upstream_key_auth_cooldown", events)

        self.upstream.reply(200, {"choices": [{"message": {"content": "OK"}}]})
        next_response = self.post(payload())
        self.assertEqual(next_response.status_code, 200)
        self.assertEqual(self.upstream.requests[1]["headers"]["Authorization"], "Bearer key-b")

    def test_non_success_audit_records_complete_upstream_error_body(self) -> None:
        payload_bytes = payload()
        body = b'{\n  "error": {\n    "message": "invalid parameter"\n  }\n}'
        self.upstream.reply(400, raw_body=body)
        response = self.post(payload_bytes)
        self.assertEqual(response.status_code, 400)
        rows = [
            json.loads(line)
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        request_row = next(row for row in rows if row["event"] == "proxy_request")
        self.assertEqual(request_row["upstream_error_body"], body.decode())
        self.assertEqual(
            request_row["upstream_request_body"],
            self.upstream.requests[0]["body"].decode(),
        )

    def test_upstream_5xx_cools_key_and_next_request_rotates(self) -> None:
        self.upstream.reply(500, {"error": {"message": "upstream failed"}})
        response = self.post(payload())
        self.assertEqual(response.status_code, 500)
        assert self.runtime.pool is not None
        self.assertEqual(self.runtime.pool.snapshot()["cooling"], 1)

        self.upstream.reply(200, {"choices": [{"message": {"content": "OK"}}]})
        next_response = self.post(payload())
        self.assertEqual(next_response.status_code, 200)
        self.assertEqual(self.upstream.requests[1]["headers"]["Authorization"], "Bearer key-b")

    def test_startup_recovers_persisted_non_schedulable_key(self) -> None:
        assert self.runtime.pool is not None
        lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        second_lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        self.runtime.pool.mark_exhausted(lease.record)
        self.runtime.pool.mark_quota_exceeded(second_lease.record, 0.0)
        lease.release()
        second_lease.release()
        self.runtime.state_store.save(self.runtime.pool)

        self.runtime.apply_config(self.runtime.config)

        snapshot = self.runtime.pool.snapshot()
        self.assertEqual(snapshot["active"], 2)
        self.assertEqual(snapshot["exhausted"], 0)
        self.assertEqual(snapshot["quota_exceeded"], 0)

    def test_health_is_public_and_metrics_requires_local_token(self) -> None:
        health = httpx.get(f"{self.url}/health", timeout=2)
        self.assertEqual(health.status_code, 200)
        unauthorized = httpx.get(f"{self.url}/metrics", timeout=2)
        self.assertEqual(unauthorized.status_code, 401)
        metrics = httpx.get(
            f"{self.url}/metrics",
            headers={"Authorization": "Bearer mem-eval-qa"},
            timeout=2,
        )
        self.assertEqual(metrics.status_code, 200)
        self.assertEqual(metrics.json()["provider"], "llm")
        self.assertEqual(metrics.json()["cache_hits"], 0)

    def test_invalid_timeout_is_rejected_before_upstream(self) -> None:
        response = httpx.post(
            f"{self.url}/v1/chat/completions",
            content=payload(),
            headers={
                "Authorization": "Bearer mem-eval-extract",
                "Content-Type": "application/json",
                "X-MemEval-Request-Timeout-Ms": "not-a-number",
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
            if calls > 0:
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(502)

        self.runtime.client.close()
        self.runtime.client = httpx.Client(transport=httpx.MockTransport(fail))
        response = self.post(payload())
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"]["code"], "upstream_transport_error")
        self.assertEqual(calls, 1)
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual(self.runtime.snapshot()["upstream_requests"], 1)
        assert self.runtime.pool is not None
        self.assertEqual(self.runtime.pool.snapshot()["cooling"], 1)

    def test_quota_probe_success_restores_key(self) -> None:
        assert self.runtime.pool is not None
        lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        self.runtime.pool.mark_quota_exceeded(lease.record, 0.0)
        lease.release()
        due = self.runtime.pool.due_quota_keys()
        self.assertEqual(len(due), 1)
        probe_lease = self.runtime.pool.acquire_quota_probe(due[0])
        self.assertIsNotNone(probe_lease)
        assert probe_lease is not None
        try:
            self.upstream.reply(200, {"choices": [{"message": {"content": "OK"}}]})
            self.runtime._probe_key(due[0])  # pylint: disable=protected-access
        finally:
            probe_lease.release()
        self.assertEqual(self.runtime.pool.snapshot()["active"], 2)
        self.assertEqual(self.runtime.snapshot()["probe"]["successes"], 1)
        self.assertEqual(json.loads(self.upstream.requests[-1]["body"])["model"], "GLM-5.2")

    def test_quota_probe_auth_failure_cools_key(self) -> None:
        assert self.runtime.pool is not None
        lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        self.runtime.pool.mark_quota_exceeded(lease.record, 0.0)
        lease.release()
        due = self.runtime.pool.due_quota_keys()
        self.assertEqual(len(due), 1)
        probe_lease = self.runtime.pool.acquire_quota_probe(due[0])
        self.assertIsNotNone(probe_lease)
        assert probe_lease is not None
        try:
            self.upstream.reply(401, {"error": {"code": "invalid_api_key"}})
            self.runtime._probe_key(due[0])  # pylint: disable=protected-access
        finally:
            probe_lease.release()

        snapshot = self.runtime.pool.snapshot()
        self.assertEqual(snapshot["cooling"], 1)
        self.assertEqual(snapshot["exhausted"], 0)
        events = [
            json.loads(line)["event"]
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("quota_probe_auth_cooldown", events)


if __name__ == "__main__":
    unittest.main()
