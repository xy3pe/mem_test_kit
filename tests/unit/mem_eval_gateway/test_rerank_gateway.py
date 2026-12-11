"""Unit tests for rerank token estimation."""

from __future__ import annotations

import json
import unittest

from mem_eval_gateway.rerank_gateway import estimate_rerank_tokens
from mem_eval_gateway.shared import GatewayError


class RerankTokenEstimateTests(unittest.TestCase):
    def test_estimates_query_and_documents_without_rewriting(self) -> None:
        body = json.dumps(
            {
                "model": "BAAI/bge-reranker-v2-m3",
                "query": "memory",
                "documents": ["alpha", "beta memory"],
            }
        ).encode()
        self.assertGreater(estimate_rerank_tokens(body), 1)

    def test_rejects_malformed_documents_before_upstream(self) -> None:
        for payload in (
            {},
            {"query": "", "documents": ["doc"]},
            {"query": "q", "documents": []},
            {"query": "q", "documents": [1]},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(GatewayError) as raised:
                    estimate_rerank_tokens(json.dumps(payload).encode())
                self.assertEqual(raised.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
