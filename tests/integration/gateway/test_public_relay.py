import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

from template.gateway.public_relay import (
    create_server,
    parse_relay_config,
)
from tests.integration.gateway.support import FakeUpstream


def payload(model: str = "GLM-5.2", *, stream: bool = False) -> bytes:
    value = {
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
    }
    if stream:
        value["stream"] = True
    return json.dumps(value).encode()


class PublicRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.upstream = FakeUpstream(base_path="/v1")
        self.upstream.start()
        self.addCleanup(self._release_upstream)
        self.addCleanup(self.upstream.close)
        self.config = self._config()
        self.server = create_server(
            self.config,
            audit_jsonl=self.root / "audit.jsonl",
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def _release_upstream(self) -> None:
        self.upstream.release_stream.set()

    def _close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _config(self, *, concurrency: int = 20, timeout: float = 5.0) -> dict:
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

    def post(
        self,
        body: bytes,
        *,
        authorization: str | None = "Bearer caller-key",
        timeout_ms: int = 4000,
    ) -> httpx.Response:
        headers = {
            "Content-Type": "application/json",
            "X-Mem2-Request-Timeout-Ms": str(timeout_ms),
            "Cookie": "session=do-not-forward",
        }
        if authorization is not None:
            headers["Authorization"] = authorization
        return httpx.post(
            f"{self.url}/v1/chat/completions",
            content=body,
            headers=headers,
            timeout=6,
        )

    def audit_rows(self) -> list[dict]:
        path = self.root / "audit.jsonl"
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]

    def test_chat_forwards_caller_key_and_body_once(self) -> None:
        response_body = b'{"choices":[{"message":{"content":"ok"}}]}'
        self.upstream.reply(200, raw_body=response_body)
        body = payload()

        response = self.post(body, authorization="Bearer caller-secret")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, response_body)
        self.assertEqual(response.headers["X-Relay-Service"], "mem2-llm-relay")
        self.assertEqual(len(self.upstream.requests), 1)
        forwarded = self.upstream.requests[0]
        self.assertEqual(forwarded["path"], "/v1/chat/completions")
        self.assertEqual(forwarded["headers"]["Authorization"], "Bearer caller-secret")
        self.assertNotIn("Cookie", forwarded["headers"])
        self.assertEqual(forwarded["body"], body)
        audit = self.audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertTrue(audit[0]["has_authorization"])
        self.assertNotIn("caller-secret", json.dumps(audit))

    def test_models_forwards_caller_key_and_query(self) -> None:
        self.upstream.reply(200, {"data": [{"id": "GLM-5.2"}]})

        response = httpx.get(
            f"{self.url}/v1/models?limit=1000",
            headers={"Authorization": "Bearer caller-models-key"},
            timeout=2,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.upstream.requests), 1)
        forwarded = self.upstream.requests[0]
        self.assertEqual(forwarded["method"], "GET")
        self.assertEqual(forwarded["path"], "/v1/models?limit=1000")
        self.assertEqual(
            forwarded["headers"]["Authorization"],
            "Bearer caller-models-key",
        )

    def test_missing_and_rejected_keys_are_upstream_auth_errors(self) -> None:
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
        self.upstream.reply(
            200,
            content_type="text/event-stream",
            stream_chunks=(b"data: first\n\n", b"data: second\n\n"),
            hold_after_first_stream_chunk=True,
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
        audit = self.audit_rows()
        self.assertEqual(len(audit), 1)
        self.assertTrue(audit[0]["stream_complete"])

    def test_admission_timeout_does_not_contact_upstream(self) -> None:
        second_server = create_server(
            self._config(concurrency=1, timeout=2),
            audit_jsonl=self.root / "admission-audit.jsonl",
        )
        second_thread = threading.Thread(
            target=second_server.serve_forever,
            daemon=True,
        )
        second_thread.start()

        def close_second_server() -> None:
            second_server.shutdown()
            second_server.server_close()
            second_thread.join(timeout=2)

        self.addCleanup(close_second_server)
        second_url = f"http://127.0.0.1:{second_server.server_port}"
        self.upstream.reply(200, {"ok": True}, delay_seconds=0.4)
        first_result: list[httpx.Response] = []

        def request(relay_url: str, timeout_ms: int) -> httpx.Response:
            return httpx.post(
                f"{relay_url}/v1/chat/completions",
                content=payload(),
                headers={
                    "Authorization": "Bearer caller-key",
                    "Content-Type": "application/json",
                    "X-Mem2-Request-Timeout-Ms": str(timeout_ms),
                },
                timeout=3,
            )

        def first_request() -> None:
            first_result.append(request(second_url, 2000))

        thread = threading.Thread(target=first_request)
        thread.start()
        deadline = time.monotonic() + 2
        while not self.upstream.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.upstream.requests), 1)

        second = request(second_url, 20)
        self.assertEqual(second.status_code, 503)
        self.assertEqual(second.json()["error"]["code"], "relay_overloaded")
        self.assertEqual(len(self.upstream.requests), 1)
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(first_result[0].status_code, 200)

    def test_invalid_payload_and_unknown_route_do_not_contact_upstream(self) -> None:
        invalid = self.post(b"[]")
        missing = httpx.post(
            f"{self.url}/not-found",
            content=payload(),
            headers={"Authorization": "Bearer caller-key"},
            timeout=2,
        )
        too_large_server = self.server
        too_large_server.config = parse_relay_config(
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
