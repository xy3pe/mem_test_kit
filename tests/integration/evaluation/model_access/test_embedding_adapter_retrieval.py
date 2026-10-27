import json
import unittest

from jiuwen_memory.common.embedder.base import Embedder
from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import (
    SimpleQueryParser,
)
from jiuwen_memory.retrieval.types import RecallChannel, RetrievalQuery

from template.evaluation.model_access.common_call import CallPolicy, HttpResponse
from template.evaluation.model_access.embedding_adapter import EmbeddingAdapter


class _Transport:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def post_json(self, url, *, headers, payload, timeout):
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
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
    def tokenize(self, text: str) -> list[str]:
        return text.split()


class EmbeddingAdapterRetrievalTests(unittest.TestCase):
    def test_simple_query_parser_uses_official_embed_query_contract(self) -> None:
        transport = _Transport()
        adapter = EmbeddingAdapter(
            model="bge-m3",
            base_url="http://gateway.test/v1",
            api_key="local-token",
            dimension=3,
            max_batch_size=64,
            policy=CallPolicy(
                max_attempts=1,
                deadline_seconds=30,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=1,
            ),
            send_dimensions=False,
            transport=transport,
        )

        self.assertIsInstance(adapter, Embedder)
        parsed = SimpleQueryParser(
            _Tokenizer(),
            embedder=adapter,
            sanitize=False,
        ).parse(RetrievalQuery(text="where did Alice go"))

        self.assertEqual(parsed.vector, [0.1, 0.2, 0.3])
        self.assertIn(RecallChannel.VECTOR, parsed.channels)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["url"], "http://gateway.test/v1/embeddings")
        self.assertEqual(transport.calls[0]["payload"]["input"], ["where did Alice go"])
        self.assertEqual(transport.calls[0]["headers"]["X-Mem2-Stage"], "embedding")


if __name__ == "__main__":
    unittest.main()
