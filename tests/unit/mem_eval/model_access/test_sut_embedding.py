"""Unit tests for native embedding provider seams and attempt observation."""

from __future__ import annotations

import json
import unittest
from collections.abc import Mapping
from typing import Any

from mem_eval.model_access.common_call import CallPolicy, HttpResponse, ModelCallError
from mem_eval.model_access.sut_embedding import (
    ObservedTransport,
    OpenAIEmbeddingSeam,
    OpenAIEmbeddingSeamConfig,
)


class _Responses:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = iter(responses)
        self.payloads: list[dict[str, Any]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        del url, headers, timeout
        self.payloads.append(dict(payload))
        return next(self.responses)


class NativeEmbeddingTests(unittest.TestCase):
    @staticmethod
    def _seam(
        responses: list[HttpResponse],
    ) -> tuple[OpenAIEmbeddingSeam, list[dict[str, Any]], _Responses]:
        rows: list[dict[str, Any]] = []
        transport = _Responses(responses)
        seam = OpenAIEmbeddingSeam(
            OpenAIEmbeddingSeamConfig(
                model="BAAI/bge-m3",
                dimensions=2,
                endpoint="http://local/v1",
                token="local-token",
                policy=CallPolicy(2, 2, 1, backoff_seconds=(0,)),
            ),
            observe=lambda **row: rows.append(row),
            transport=transport,
        )
        return seam, rows, transport

    def test_retry_counts_only_real_attempts_and_missing_usage_is_not_zero(self) -> None:
        seam, rows, transport = self._seam(
            [
                HttpResponse(503, {}, b'{"error":{"message":"transient"}}'),
                HttpResponse(
                    200,
                    {"X-MemEval-Cache-Status": "hit"},
                    json.dumps(
                        {
                            "data": [{"index": 0, "embedding": [1, 2]}],
                            "usage": {
                                "prompt_tokens": 7,
                                "completion_tokens": 0,
                                "total_tokens": 7,
                            },
                        }
                    ).encode(),
                ),
            ]
        )
        self.assertEqual(seam.embed(["unchanged"]), [[1, 2]])
        self.assertEqual(len(transport.payloads), 2)
        self.assertTrue(
            all(
                payload == {"model": "BAAI/bge-m3", "input": ["unchanged"]}
                for payload in transport.payloads
            )
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["state"], "failed")
        self.assertEqual(rows[0]["usage_status"], "missing")
        self.assertEqual(rows[1]["state"], "succeeded")
        self.assertEqual(rows[1]["usage_status"], "cache")
        self.assertEqual(rows[1]["usage"]["total_tokens"], 7)
        self.assertEqual(rows[1]["metadata"]["attempt"], 2)
        self.assertEqual(
            rows[0]["metadata"]["logical_request_id"],
            rows[1]["metadata"]["logical_request_id"],
        )

    def test_dimension_validation_preserves_provider_usage_on_failure(self) -> None:
        seam, rows, _ = self._seam(
            [
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "data": [{"index": 0, "embedding": [1]}],
                            "usage": {
                                "prompt_tokens": 9,
                                "completion_tokens": 0,
                                "total_tokens": 9,
                            },
                        }
                    ).encode(),
                )
            ]
        )
        with self.assertRaises(ModelCallError):
            seam.embed(["text"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["usage"]["total_tokens"], 9)
        self.assertEqual(rows[0]["state"], "failed")

    def test_non_object_json_still_records_the_failed_provider_attempt(self) -> None:
        rows: list[dict[str, Any]] = []
        response = HttpResponse(200, {}, b"[]")
        transport = ObservedTransport(
            lambda **row: rows.append(row),
            _Responses([response]),
            dimensions=2,
        )
        self.assertIs(
            transport.post_json(
                "http://local/v1/embeddings",
                headers={},
                payload={"model": "BAAI/bge-m3", "input": ["text"]},
                timeout=1,
            ),
            response,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "failed")
        self.assertEqual(rows[0]["usage_status"], "missing")
        self.assertEqual(rows[0]["metadata"]["http_status"], 200)


if __name__ == "__main__":
    unittest.main()
