"""Integration tests for standalone caller-key PublicRelayHTTPServer."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import httpx

from mem_eval_gateway.public_relay import (
    RELAY_SERVICE_HEADER,
    RELAY_SERVICE_NAME,
    RelayConfig,
    create_server,
    parse_relay_config,
)
from tests.integration.mem_eval_gateway.support import FakeUpstream


def payload(model: str = "GLM-5.2", *, stream: bool = False) -> bytes:
    value: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
    }
    if stream:
        value["stream"] = True
    return json.dumps(value).encode()


class PublicRelayIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.audit_path = self.root / "relay-audit.jsonl"
        self.server = create_server(self._config(), audit_jsonl=self.audit_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def _config(self, *, concurrency: int = 20, timeout: float = 5.0) -> RelayConfig:
        return parse_relay_config(
            {
                "schema_version": 1,
                "revision": 7,
                "upstream_base_url": self.upstream.url,
                "max_upstream_concurrency": concurrency,
                "request_timeout_seconds": timeout,
                "max_body_bytes": 1024 * 1024,
            }
        )

    def _close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post(
        self,
        body: bytes,
        *,
        authorization: str | None = "Bearer caller-key",
    ) -> httpx.Response:
        headers = {"Content-Type": "application/json"}
        if authorization is not None:
            headers["Authorization"] = authorization
        return httpx.post(
            f"{self.url}/v1/chat/completions",
            content=body,
            headers=headers,
            timeout=5,
        )

    def wait_for_audit(self, expected: int) -> str:
        # The handler flushes the response before appending its audit row in finally.
        deadline = time.monotonic() + 2
        while True:
            data = self.audit_path.read_bytes()
            count = data.count(b"\n")
            if count >= expected and data.endswith(b"\n"):
                self.assertEqual(count, expected, "unexpected number of relay audit rows")
                return data.decode("utf-8")
            if time.monotonic() >= deadline:
                self.fail(f"Expected {expected} complete relay audit rows, found {count}")
            time.sleep(0.01)

    def test_health_models_and_buffered_chat_passthrough(self) -> None:
        health = httpx.get(f"{self.url}/health", timeout=2)
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["service"], RELAY_SERVICE_NAME)
        self.assertEqual(health.headers[RELAY_SERVICE_HEADER], RELAY_SERVICE_NAME)

        self.upstream.reply(200, {"data": [{"id": "GLM-5.2"}]})
        models = httpx.get(
            f"{self.url}/v1/models?limit=10",
            headers={"Authorization": "Bearer caller-models-key"},
            timeout=2,
        )
        self.assertEqual(models.status_code, 200)
        self.assertEqual(self.upstream.requests[-1]["path"], "/v1/models?limit=10")
        self.assertEqual(
            self.upstream.requests[-1]["headers"]["Authorization"],
            "Bearer caller-models-key",
        )

        reply_body = b'{"choices":[{"message":{"content":"relay-ok"}}]}'
        self.upstream.reply(200, raw_body=reply_body)
        chat = self.post(payload(), authorization="Bearer caller-chat-key")
        self.assertEqual(chat.status_code, 200)
        self.assertEqual(chat.content, reply_body)
        self.assertEqual(
            self.upstream.requests[-1]["headers"]["Authorization"],
            "Bearer caller-chat-key",
        )
        audit_text = self.wait_for_audit(expected=2)
        self.assertCountEqual(
            [json.loads(line)["route"] for line in audit_text.splitlines()],
            ["/v1/models", "/v1/chat/completions"],
        )
        self.assertNotIn("caller-models-key", audit_text)
        self.assertNotIn("caller-chat-key", audit_text)

    def test_transparently_relays_upstream_auth_and_error_statuses(self) -> None:
        for status in (401, 403, 429, 500):
            with self.subTest(status=status):
                response_body = json.dumps({"error": {"status": status}}).encode()
                self.upstream.reply(status, raw_body=response_body)
                response = self.post(
                    payload(),
                    authorization=None if status == 401 else "Bearer caller-key",
                )
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.content, response_body)
                forwarded = self.upstream.requests[-1]
                if status == 401:
                    self.assertNotIn("Authorization", forwarded["headers"])

    def test_stream_is_forwarded_before_upstream_completes(self) -> None:
        self.upstream.reply_stream(
            200,
            (b"data: first\n\n", b"data: second\n\n"),
            content_type="text/event-stream",
            hold_after_first=True,
        )
        with httpx.stream(
            "POST",
            f"{self.url}/v1/chat/completions",
            content=payload(stream=True),
            headers={
                "Authorization": "Bearer caller-stream-key",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
            timeout=5,
        ) as response:
            self.assertEqual(response.status_code, 200)
            raw = response.iter_raw()
            first = next(raw)
            self.assertIn(b"data: first", first)
            self.upstream.release_stream.set()
            remaining = b"".join(raw)
        self.assertIn(b"data: second", remaining)
        audit = json.loads(self.wait_for_audit(expected=1))
        self.assertEqual(audit["route"], "/v1/chat/completions")
        self.assertTrue(audit["stream_complete"])

    def test_admission_timeout_does_not_contact_upstream(self) -> None:
        second_server = create_server(
            self._config(concurrency=1),
            audit_jsonl=self.root / "admission-audit.jsonl",
        )
        second_thread = threading.Thread(target=second_server.serve_forever, daemon=True)
        second_thread.start()

        def close_second_server() -> None:
            second_server.shutdown()
            second_server.server_close()
            second_thread.join(timeout=2)

        self.addCleanup(close_second_server)
        endpoint = f"http://127.0.0.1:{second_server.server_port}/v1/chat/completions"
        # Hold the only admission slot until the second response arrives. An elapsed
        # sleep cannot guarantee overlap when a busy runner opens the second connection.
        self.upstream.reply_stream(
            200, (b"first", b"last"), content_type="text/event-stream", hold_after_first=True
        )
        headers = {"Authorization": "Bearer caller-key", "Content-Type": "application/json"}
        with (
            httpx.Client(headers=headers, timeout=5, trust_env=False) as client,
            client.stream("POST", endpoint, content=payload(stream=True)) as first,
        ):
            try:
                self.assertEqual(first.status_code, 200)
                chunks = first.iter_raw()
                self.assertEqual(next(chunks), b"first")
                self.assertEqual(len(self.upstream.requests), 1)
                second = client.post(
                    endpoint, content=payload(), headers={"X-MemEval-Request-Timeout-Ms": "20"}
                )
                self.assertEqual(second.status_code, 503)
                self.assertEqual(second.json()["error"]["code"], "relay_overloaded")
                self.assertEqual(len(self.upstream.requests), 1)
            finally:
                self.upstream.release_stream.set()
            self.assertEqual(b"".join(chunks), b"last")

    def test_invalid_payload_and_unknown_route_do_not_contact_upstream(self) -> None:
        invalid = self.post(b"[]")
        missing = httpx.post(
            f"{self.url}/not-found",
            content=payload(),
            headers={"Authorization": "Bearer caller-key"},
            timeout=2,
        )
        self.server.config = parse_relay_config(
            {
                "schema_version": 1,
                "revision": 8,
                "upstream_base_url": self.upstream.url,
                "max_upstream_concurrency": 20,
                "request_timeout_seconds": 5,
                "max_body_bytes": 4,
            }
        )
        too_large = self.post(payload())

        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(too_large.status_code, 413)
        self.assertEqual(self.upstream.requests, [])


if __name__ == "__main__":
    unittest.main()
