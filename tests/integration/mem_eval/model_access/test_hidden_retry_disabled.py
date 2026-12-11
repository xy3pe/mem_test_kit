"""Integration tests verifying one business attempt sends at most one HTTP request."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mem_eval.model_access.common_call import CallPolicy, HttpxTransport, ModelCallError
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig
from mem_eval.model_access.llm_stage import LLMStage


class CaptureHandler(BaseHTTPRequestHandler):
    calls: list[dict[str, Any]] = []
    responses: list[tuple[int, dict[str, Any]]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        type(self).calls.append(
            {
                "path": self.path,
                "headers": dict(self.headers),
                "body": body,
            }
        )
        status, payload = type(self).responses.pop(0)
        encoded = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        _ = self
        del format, args


class HiddenRetryDisabledTests(unittest.TestCase):
    server: ThreadingHTTPServer
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        CaptureHandler.calls = []
        CaptureHandler.responses = []
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def adapter(self, max_attempts: int) -> LLMAdapter:
        return LLMAdapter(
            LLMAdapterConfig(
                stage=LLMStage.EXTRACT,
                model="model",
                base_url=f"http://127.0.0.1:{self.server.server_port}/v1",
                api_key="local-token",
                policy=CallPolicy(
                    max_attempts=max_attempts,
                    deadline_seconds=30,
                    attempt_timeout_seconds=5,
                    empty_output_max_attempts=1,
                    backoff_seconds=(0,),
                ),
                token_limit_enabled=False,
                reasoning_effort="high",
                audit_file=Path(self.temporary.name) / "audit.jsonl",
            ),
            transport=HttpxTransport(),
        )

    def test_one_successful_business_attempt_sends_one_http_request(self) -> None:
        CaptureHandler.responses = [
            (
                200,
                {"choices": [{"message": {"content": '{"facts":[]}'}, "finish_reason": "stop"}]},
            )
        ]
        result = self.adapter(1).chat_result(
            [{"role": "user", "content": "extract"}], temperature=0
        )
        self.assertEqual(result.attempts, 1)
        self.assertEqual(len(CaptureHandler.calls), 1)
        call = CaptureHandler.calls[0]
        self.assertEqual(call["path"], "/v1/chat/completions")
        self.assertEqual(call["headers"]["X-MemEval-Stage"], "extract")
        self.assertEqual(call["body"]["reasoning_effort"], "high")
        self.assertNotIn("max_tokens", call["body"])

    def test_rate_limited_business_attempt_does_not_multiply_http_requests(self) -> None:
        CaptureHandler.responses = [(429, {"error": {"message": "rate limited"}})]
        with self.assertRaises(ModelCallError):
            self.adapter(1).chat([{"role": "user", "content": "extract"}], temperature=0)
        self.assertEqual(len(CaptureHandler.calls), 1)

    def test_business_retry_has_stable_logical_id_and_unique_attempt_id(self) -> None:
        CaptureHandler.responses = [
            (429, {"error": {"message": "rate limited"}}),
            (
                200,
                {"choices": [{"message": {"content": '{"facts":[]}'}, "finish_reason": "stop"}]},
            ),
        ]
        result = self.adapter(2).chat_result(
            [{"role": "user", "content": "extract"}], temperature=0
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(CaptureHandler.calls), 2)
        audit_text = (Path(self.temporary.name) / "audit.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in audit_text.splitlines()]
        self.assertEqual([row["status"] for row in rows], ["error", "success"])
        self.assertEqual(len({row["logical_request_id"] for row in rows}), 1)
        self.assertEqual(len({row["business_attempt_id"] for row in rows}), 2)


if __name__ == "__main__":
    unittest.main()
