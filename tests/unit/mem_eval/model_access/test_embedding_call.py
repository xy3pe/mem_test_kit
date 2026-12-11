"""Unit tests for ``EmbeddingCall`` retries, protocol checks, and audit metadata."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mem_eval.model_access.common_call import (
    CallPolicy,
    FailureClass,
    HttpResponse,
    ModelCallContext,
    ModelCallError,
)
from mem_eval.model_access.embedding_call import (
    EmbeddingCall,
    EmbeddingCallConfig,
    EmbeddingResult,
)
from mem_eval.model_access.embedding_request import EmbeddingRequest


def response(
    status: int,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"content-type": "application/json", **(headers or {})},
        body=json.dumps(payload).encode(),
    )


def raw_response(status: int, body: str) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"Content-Type": "text/plain"},
        body=body.encode(),
    )


def vectors(
    *items: tuple[int, list[float]],
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    return response(
        200,
        {
            "data": [{"index": index, "embedding": vector} for index, vector in items],
            "usage": {"total_tokens": 2},
        },
        headers=headers,
    )


class FakeTransport:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        del timeout
        self.calls.append({"url": url, "headers": dict(headers), "payload": dict(payload)})
        return self.responses.pop(0)


class EmbeddingCallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def execute(
        self,
        transport: FakeTransport,
        *,
        request: EmbeddingRequest | None = None,
        max_attempts: int = 3,
        sleeps: list[float] | None = None,
    ) -> EmbeddingResult:
        captured = sleeps if sleeps is not None else []
        call = EmbeddingCall(
            EmbeddingCallConfig(
                endpoint="http://gateway.test/v1",
                api_key="local-token",
                policy=CallPolicy(
                    max_attempts=max_attempts,
                    deadline_seconds=30,
                    attempt_timeout_seconds=5,
                    empty_output_max_attempts=1,
                    backoff_seconds=(0.25,),
                ),
                audit_file=Path(self.temporary.name) / "audit.jsonl",
            ),
            transport=transport,
            sleep=captured.append,
        )
        return call.execute(
            request or EmbeddingRequest(model="bge-m3", inputs=("a", "b"), expected_dimensions=3),
            ModelCallContext(run_id="run", correlation_id="embedding-logical"),
        )

    def test_dimensions_are_validated_even_when_not_sent(self) -> None:
        transport = FakeTransport([vectors((1, [4, 5, 6]), (0, [1, 2, 3]))])
        result = self.execute(transport)
        self.assertEqual(result.vectors, [[1, 2, 3], [4, 5, 6]])
        self.assertNotIn("dimensions", transport.calls[0]["payload"])
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Stage"], "embedding")
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Request-Timeout-Ms"], "5000")

    def test_non_json_overload_is_retried(self) -> None:
        transport = FakeTransport(
            [raw_response(503, "service overloaded"), vectors((0, [1, 2, 3]))]
        )
        sleeps: list[float] = []
        result = self.execute(
            transport,
            request=EmbeddingRequest(model="bge-m3", inputs=("a",), expected_dimensions=3),
            sleeps=sleeps,
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(sleeps), 1)

    def test_invalid_request_can_retry_three_times_before_success(self) -> None:
        transport = FakeTransport(
            [
                response(400, {"code": 20015, "message": "parameter invalid"}),
                response(400, {"code": 20015, "message": "parameter invalid"}),
                vectors((0, [1, 2, 3]), (1, [4, 5, 6])),
            ]
        )
        sleeps: list[float] = []
        result = self.execute(transport, sleeps=sleeps)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(0 < value <= 0.25 for value in sleeps))
        audit_lines = (
            (Path(self.temporary.name) / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        )
        rows = [json.loads(line) for line in audit_lines]
        self.assertEqual([row["status"] for row in rows], ["error", "error", "success"])

    def test_dimension_mismatch_is_protocol_invalid_and_not_retried(self) -> None:
        transport = FakeTransport([vectors((0, [1, 2]), (1, [3, 4]))])
        with self.assertRaises(ModelCallError) as raised:
            self.execute(transport)
        self.assertEqual(raised.exception.failure_class, FailureClass.PROTOCOL_INVALID)
        self.assertEqual(len(transport.calls), 1)

    def test_cardinality_mismatch_is_not_retried(self) -> None:
        transport = FakeTransport([vectors((0, [1, 2, 3]))])
        with self.assertRaises(ModelCallError) as raised:
            self.execute(transport)
        self.assertEqual(raised.exception.failure_class, FailureClass.PROTOCOL_INVALID)
        self.assertEqual(len(transport.calls), 1)

    def test_rate_limit_rotates_without_sleep(self) -> None:
        transport = FakeTransport(
            [
                response(
                    429,
                    {
                        "code": 50609,
                        "message": "request was rejected due to rate limiting",
                        "data": "",
                    },
                ),
                vectors((0, [1, 2, 3]), (1, [4, 5, 6])),
            ]
        )
        sleeps: list[float] = []
        result = self.execute(transport, sleeps=sleeps)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(sleeps, [])

    def test_retry_reuses_attempt_id_generated_before_each_send(self) -> None:
        transport = FakeTransport(
            [
                response(429, {"message": "rate limited"}),
                vectors((0, [1, 2, 3]), (1, [4, 5, 6])),
            ]
        )
        with patch(
            "mem_eval.model_access.embedding_call.uuid.uuid4",
            side_effect=[
                SimpleNamespace(hex="attempt-1"),
                SimpleNamespace(hex="attempt-2"),
            ],
        ) as uuid4:
            self.execute(transport)
        self.assertEqual(uuid4.call_count, 2)
        audit_lines = (
            (Path(self.temporary.name) / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        )
        rows = [json.loads(line) for line in audit_lines]
        self.assertEqual([row["business_attempt_id"] for row in rows], ["attempt-1", "attempt-2"])

    def test_overload_retries_with_backoff(self) -> None:
        transport = FakeTransport(
            [
                response(503, {"code": 50505, "message": "Model service overloaded"}),
                vectors((0, [1, 2, 3]), (1, [4, 5, 6])),
            ]
        )
        sleeps: list[float] = []
        result = self.execute(transport, sleeps=sleeps)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(sleeps), 1)

    def test_lowercase_cache_header_and_gateway_metadata_are_audited(self) -> None:
        transport = FakeTransport(
            [
                response(
                    200,
                    {
                        "data": [
                            {"index": 0, "embedding": [1, 2, 3]},
                            {"index": 1, "embedding": [4, 5, 6]},
                        ],
                    },
                    headers={
                        "x-memeval-cache-status": "hit",
                        "x-memeval-key-id": "opaque-key",
                        "x-memeval-key-state": "cache",
                        "x-memeval-scheduler-reason": "cache_hit",
                        "x-memeval-admission-wait-ms": "1.250",
                        "x-memeval-upstream-elapsed-ms": "0",
                    },
                )
            ]
        )
        result = self.execute(transport)
        self.assertEqual(result.cache_status, "hit")
        row = json.loads((Path(self.temporary.name) / "audit.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(row["cache_status"], "hit")
        self.assertEqual(row["gateway_key_id"], "opaque-key")
        self.assertEqual(row["gateway_admission_wait_ms"], 1.25)
        self.assertEqual(row["logical_request_id"], row["correlation_id"])
        self.assertTrue(row["business_attempt_id"])

    def test_nonfinite_vector_is_protocol_invalid(self) -> None:
        transport = FakeTransport([vectors((0, [1, float("nan"), 3]), (1, [4, 5, 6]))])
        with self.assertRaises(ModelCallError) as raised:
            self.execute(transport)
        self.assertEqual(raised.exception.failure_class, FailureClass.PROTOCOL_INVALID)
        self.assertEqual(len(transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
