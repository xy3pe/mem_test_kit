"""Integration tests for exact-chat-v1 dedup cache, refresh, truncation, and IO capture."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.model_access.common_call import CallPolicy, FailureClass, ModelCallError
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig
from mem_eval.model_access.llm_stage import LLMStage

CANDIDATE_A = "11111111-1111-4111-8111-111111111111"
MODEL = "dedup-test-model"


def _chat_response(assistant_content: str, *, finish_reason: str = "stop") -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {"content": assistant_content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    }


class _CachingGatewayHandler(BaseHTTPRequestHandler):
    cache: dict[str, bytes] = {}
    upstream_replies: list[dict[str, Any]] = []
    upstream_requests: list[dict[str, Any]] = []
    cache_statuses: list[str] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        payload = json.loads(raw)
        profile = self.headers.get("X-MemEval-Cache-Profile", "")
        action = self.headers.get("X-MemEval-Cache-Action", "default")
        key = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        if profile == "exact-chat-v1" and action != "refresh" and key in type(self).cache:
            body = type(self).cache[key]
            cache_status = "hit"
        else:
            type(self).upstream_requests.append({"headers": dict(self.headers), "body": payload})
            reply = type(self).upstream_replies.pop(0)
            body = json.dumps(reply).encode("utf-8")
            finish_reason = reply["choices"][0].get("finish_reason", "")
            if profile == "exact-chat-v1" and finish_reason != "length":
                type(self).cache[key] = body
            cache_status = "miss" if profile else "bypass"

        type(self).cache_statuses.append(cache_status)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-MemEval-Cache-Status", cache_status)
        self.send_header("X-MemEval-Cache-Action", action)
        self.send_header("X-MemEval-Cache-Key-Sha256", key)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        _ = self
        del format, args


class DedupCacheContractTests(unittest.TestCase):
    server: ThreadingHTTPServer
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _CachingGatewayHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        _CachingGatewayHandler.cache = {}
        _CachingGatewayHandler.upstream_replies = []
        _CachingGatewayHandler.upstream_requests = []
        _CachingGatewayHandler.cache_statuses = []
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}/v1"

    def adapter(self, stage: LLMStage, *, max_attempts: int = 1) -> LLMAdapter:
        return LLMAdapter(
            LLMAdapterConfig(
                stage=stage,
                model=MODEL,
                base_url=self.endpoint,
                api_key="mem-eval-extract",
                policy=CallPolicy(
                    max_attempts=max_attempts,
                    deadline_seconds=5,
                    attempt_timeout_seconds=5,
                    empty_output_max_attempts=1,
                    backoff_seconds=(0.0,),
                ),
                default_temperature=0.0,
                token_limit_enabled=False,
                reasoning_effort="high",
                audit_file=self.root / "samples/attempt/api_audit.jsonl",
            )
        )

    def test_exact_repeat_hits_cache_and_preserves_uuid_verbatim(self) -> None:
        content = json.dumps([{"candidate_id": CANDIDATE_A, "decision": "update"}])
        _CachingGatewayHandler.upstream_replies = [_chat_response(content)]
        messages = [
            {"role": "system", "content": "Dedup candidates."},
            {"role": "user", "content": f"Candidate {CANDIDATE_A}: Alice likes green tea."},
        ]
        first = self.adapter(LLMStage.DEDUP_BATCH).chat_result(messages)
        second = self.adapter(LLMStage.DEDUP_BATCH).chat_result(messages)
        self.assertEqual(first.content, content)
        self.assertEqual(second.content, content)
        self.assertEqual(len(_CachingGatewayHandler.upstream_requests), 1)
        self.assertEqual(_CachingGatewayHandler.cache_statuses, ["miss", "hit"])
        self.assertIn(
            CANDIDATE_A,
            _CachingGatewayHandler.upstream_requests[0]["body"]["messages"][1]["content"],
        )

    def test_truncated_length_response_is_rejected_and_not_cached(self) -> None:
        _CachingGatewayHandler.upstream_replies = [
            _chat_response("[]", finish_reason="length"),
            _chat_response("[]", finish_reason="length"),
        ]
        messages = [{"role": "user", "content": "dedup payload"}]
        for _ in range(2):
            with self.assertRaises(ModelCallError) as raised:
                self.adapter(LLMStage.DEDUP_BATCH).chat_result(messages)
            self.assertEqual(raised.exception.failure_class, FailureClass.LENGTH_TRUNCATED)
        self.assertEqual(len(_CachingGatewayHandler.upstream_requests), 2)
        self.assertEqual(_CachingGatewayHandler.cache_statuses, ["miss", "miss"])

    def test_dedup_batch_io_capture_records_complete_io_linked_to_audit(self) -> None:
        content = json.dumps(
            [{"candidate_id": CANDIDATE_A, "decision": "update", "reason": "more specific"}]
        )
        reply = _chat_response(content)
        _CachingGatewayHandler.upstream_replies = [reply]
        with patch.dict(
            os.environ,
            {
                "MODEL_IO_CAPTURE_ENABLED": "true",
                "MODEL_IO_CAPTURE_STAGES": "dedup.batch",
                "MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE": "1",
                "MODEL_IO_CAPTURE_MAX_CASE_BYTES": "262144",
            },
            clear=False,
        ):
            result = self.adapter(LLMStage.DEDUP_BATCH).chat_result(
                [{"role": "user", "content": f"Candidate {CANDIDATE_A}"}]
            )
        self.assertEqual(result.content, content)
        capture_path = self.root / "samples/attempt/diagnostics/model_io_capture.jsonl"
        self.assertTrue(capture_path.is_file())
        captured = json.loads(capture_path.read_text(encoding="utf-8"))
        self.assertEqual(captured["event"], "model_io_capture")
        self.assertEqual(captured["stage"], "dedup.batch")
        self.assertEqual(captured["assistant_content"], content)
        self.assertEqual(json.loads(captured["response_body"]), reply)
        audit_text = (self.root / "samples/attempt/api_audit.jsonl").read_text(encoding="utf-8")
        audit_rows = [json.loads(line) for line in audit_text.splitlines()]
        self.assertEqual(audit_rows[0]["io_capture_status"], "captured")


if __name__ == "__main__":
    unittest.main()
