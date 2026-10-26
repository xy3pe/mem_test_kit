import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.model_access.common_call import (
    CallPolicy,
    FailureClass,
    HttpResponse,
    ModelCallContext,
    ModelCallError,
)
from template.evaluation.model_access.embedding_call import EmbeddingCall
from template.evaluation.model_access.embedding_request import EmbeddingRequest


def response(status: int, payload: dict) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"Content-Type": "application/json"},
        body=json.dumps(payload).encode(),
    )


def raw_response(status: int, body: str) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"Content-Type": "text/plain"},
        body=body.encode(),
    )


def vectors(*items: tuple[int, list[float]]) -> HttpResponse:
    return response(
        200,
        {
            "data": [
                {"index": index, "embedding": vector}
                for index, vector in items
            ],
            "usage": {"total_tokens": 2},
        },
    )


class FakeTransport:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post_json(self, url, *, headers, payload, timeout):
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
    ):
        captured = sleeps if sleeps is not None else []
        call = EmbeddingCall(
            endpoint="http://gateway.test/v1",
            api_key="local-token",
            policy=CallPolicy(
                max_attempts=max_attempts,
                deadline_seconds=30,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=1,
                backoff_seconds=(0.25,),
            ),
            transport=transport,
            audit_file=Path(self.temporary.name) / "audit.jsonl",
            sleep=captured.append,
        )
        return call.execute(
            request
            or EmbeddingRequest(
                model="bge-m3",
                inputs=("a", "b"),
                expected_dimensions=3,
            ),
            ModelCallContext(run_id="run"),
        )

    def test_dimensions_are_validated_even_when_not_sent(self) -> None:
        transport = FakeTransport(
            [vectors((1, [4, 5, 6]), (0, [1, 2, 3]))]
        )
        result = self.execute(transport)
        self.assertEqual(result.vectors, [[1, 2, 3], [4, 5, 6]])
        self.assertNotIn("dimensions", transport.calls[0]["payload"])
        self.assertEqual(transport.calls[0]["headers"]["X-Mem2-Stage"], "embedding")
        self.assertEqual(
            transport.calls[0]["headers"]["X-Mem2-Request-Timeout-Ms"],
            "5000",
        )

    def test_non_json_overload_is_retried(self) -> None:
        transport = FakeTransport(
            [raw_response(503, "service overloaded"), vectors((0, [1, 2, 3]))]
        )
        sleeps: list[float] = []
        result = self.execute(
            transport,
            request=EmbeddingRequest(
                model="bge-m3",
                inputs=("a",),
                expected_dimensions=3,
            ),
            sleeps=sleeps,
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(sleeps), 1)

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

    def test_overload_retries_with_backoff(self) -> None:
        transport = FakeTransport(
            [
                response(
                    503,
                    {"code": 50505, "message": "Model service overloaded"},
                ),
                vectors((0, [1, 2, 3]), (1, [4, 5, 6])),
            ]
        )
        sleeps: list[float] = []
        result = self.execute(transport, sleeps=sleeps)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(sleeps), 1)

    def test_nonfinite_vector_is_protocol_invalid(self) -> None:
        transport = FakeTransport(
            [vectors((0, [1, float("nan"), 3]), (1, [4, 5, 6]))]
        )
        with self.assertRaises(ModelCallError) as raised:
            self.execute(transport)
        self.assertEqual(raised.exception.failure_class, FailureClass.PROTOCOL_INVALID)
        self.assertEqual(len(transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
