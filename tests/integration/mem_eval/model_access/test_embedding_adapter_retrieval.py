"""Integration tests for ``EmbeddingAdapter`` and loopback HTTP embedding calls."""

from __future__ import annotations

import json
import threading
import unittest
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from mem_eval.model_access.common_call import (
    CallPolicy,
    HttpResponse,
    HttpxTransport,
    ModelCallContext,
)
from mem_eval.model_access.embedding_call import EmbeddingCall, EmbeddingCallConfig
from mem_eval.model_access.embedding_request import EmbeddingRequest


class _EmbeddingHandler(BaseHTTPRequestHandler):
    calls: list[dict[str, Any]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        type(self).calls.append({"path": self.path, "headers": dict(self.headers), "body": body})
        encoded = json.dumps(
            {
                "data": [
                    {"index": idx, "embedding": [0.1, 0.2, 0.3]}
                    for idx, _ in enumerate(body["input"])
                ],
                "usage": {"total_tokens": 3},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        _ = self
        del format, args


class _Transport:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        self.calls.append(
            {"url": url, "headers": dict(headers), "payload": dict(payload), "timeout": timeout}
        )
        return HttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
                    "usage": {"total_tokens": 3},
                }
            ).encode(),
        )


class _Tokenizer:
    @staticmethod
    def tokenize(text: str) -> list[str]:
        return text.split()


class EmbeddingAdapterRetrievalTests(unittest.TestCase):
    def test_loopback_http_embedding_call_returns_ordered_vectors(self) -> None:
        _EmbeddingHandler.calls = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _EmbeddingHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            call = EmbeddingCall(
                EmbeddingCallConfig(
                    endpoint=f"http://127.0.0.1:{server.server_port}/v1",
                    api_key="local-token",
                    policy=CallPolicy(1, 30, 5, empty_output_max_attempts=1),
                ),
                transport=HttpxTransport(),
            )
            result = call.execute(
                EmbeddingRequest(
                    model="bge-m3",
                    inputs=("where did Alice go",),
                    expected_dimensions=3,
                ),
                ModelCallContext(run_id="run"),
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertEqual(result.vectors, [[0.1, 0.2, 0.3]])
        self.assertEqual(len(_EmbeddingHandler.calls), 1)
        self.assertEqual(_EmbeddingHandler.calls[0]["path"], "/v1/embeddings")
        self.assertEqual(_EmbeddingHandler.calls[0]["headers"]["X-MemEval-Stage"], "embedding")

    def test_simple_query_parser_uses_official_embed_query_contract(self) -> None:
        pytest.importorskip("jiuwen_memory")
        from jiuwen_memory.common.embedder.base import Embedder
        from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import (
            SimpleQueryParser,
        )
        from jiuwen_memory.retrieval.types import RecallChannel, RetrievalQuery

        from mem_eval.model_access.embedding_adapter import (
            EmbeddingAdapter,
            EmbeddingAdapterConfig,
        )

        transport = _Transport()
        adapter = EmbeddingAdapter(
            EmbeddingAdapterConfig(
                model="bge-m3",
                base_url="http://gateway.test/v1",
                api_key="local-token",
                dimension=3,
                max_batch_size=64,
                policy=CallPolicy(1, 30, 5, empty_output_max_attempts=1),
                send_dimensions=False,
            ),
            transport=transport,
        )
        self.assertIsInstance(adapter, Embedder)
        parsed = SimpleQueryParser(_Tokenizer(), embedder=adapter, sanitize=False).parse(
            RetrievalQuery(text="where did Alice go")
        )
        self.assertEqual(parsed.vector, [0.1, 0.2, 0.3])
        self.assertIn(RecallChannel.VECTOR, parsed.channels)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["url"], "http://gateway.test/v1/embeddings")


if __name__ == "__main__":
    unittest.main()
