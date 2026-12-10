"""Regression tests for persisted cross-version replies and mixed embedding batches."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import response_transport as cache
from evaluation.model_access.common_call import HttpResponse


class FakeUpstream:
    def __init__(self):
        self.calls = []
        self.reasoning = False
        self.content = "recorded text"

    def post_json(self, url, *, headers, payload, timeout):
        self.calls.append((url, payload))
        if "input" in payload:
            data = [{"index": i, "embedding": [float(len(text))] * 1024}
                    for i, text in reversed(list(enumerate(payload["input"])))]
            doc = {"data": data}
        else:
            message = {"content": self.content}
            if self.reasoning:
                message["reasoning_content"] = "unexpected"
            doc = {
                "id": "full-response",
                "choices": [{"message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
            }
        return HttpResponse(200, {}, json.dumps(doc).encode())


class CacheIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        env = {"MINI8_CACHE_DIR": self.temp.name, "MINI8_EMBED_DIGEST": "vector-revision-1",
               "API_BASE": "http://example.invalid/v1", "MINI8_LLM_RPM": "60000"}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        cache.init_vectors()
        self.upstream = FakeUpstream()
        self.transport = cache.LocalTransport(self.upstream)

    def tearDown(self):
        self.restart()
        self.env.stop()
        self.temp.cleanup()

    def restart(self):
        store = cache._STORES.pop(Path(self.temp.name) / "llm-responses.sqlite3", None)
        if store:
            store.close()

    def chat(self, limit=65536):
        return self.transport.post_json(
            "http://example.invalid/v1/chat/completions",
            headers={
                "X-Mem2-Stage": "answer",
                "X-Mem2-Cache-Profile": "exact-chat-v1",
            },
            payload={
                "model": cache.MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": limit,
            },
            timeout=1,
        )

    def embed(self, texts):
        return self.transport.post_json(
            "http://unit.invalid/v1/embeddings",
            headers={"X-Mem2-Stage": "embedding"},
            payload={"model": "test", "input": texts},
            timeout=1,
        )

    def test_restarts_preserve_full_response_and_changed_request_misses(self):
        first = self.chat()
        self.restart()
        with patch.dict(os.environ, {"SUT_COMMIT":"different-commit"}):
            self.transport.response_check = lambda content: "new-parser-rejects"
            second = self.chat()
            self.assertEqual(second.body,first.body)
            self.assertEqual(second.header("X-Mem2-Cache-Status"),"hit")
        self.assertEqual(len(self.upstream.calls),1)
        self.assertEqual(self.chat(8192).header("X-Mem2-Cache-Status"),"miss")

    def test_thinking_violation_is_never_cached(self):
        self.upstream.reasoning = True
        self.assertEqual(self.chat().status_code,422)
        self.restart()
        self.upstream.reasoning = False
        self.assertEqual(self.chat().header("X-Mem2-Cache-Status"),"miss")

    def test_embedding_partial_miss_preserves_duplicates_and_order(self):
        self.embed(["a","bb"])
        mixed = self.embed(["bb","ccc","a","ccc"])
        self.assertEqual(self.upstream.calls[-1][1]["input"],["ccc"])
        self.assertEqual([x["embedding"][0] for x in mixed.json()["data"]],[2,3,1,3])
        self.assertEqual(self.embed(["ccc","bb"]).header("X-Mem2-Cache-Status"),"hit")
        with patch.dict(os.environ, {"MINI8_EMBED_DIGEST":"different-digest"}):
            self.assertEqual(self.embed(["a"]).header("X-Mem2-Cache-Status"),"miss")

    def test_cache_action_refresh_overwrites_row_and_records_provenance(self):
        self.upstream.content = "first-answer"
        first = self.chat()
        self.assertEqual(first.header("X-Mem2-Cache-Status"), "miss")
        key_hex = first.header("X-Mem2-Cache-Key-Sha256")
        self.assertEqual(len(key_hex), 64)

        self.upstream.content = "refreshed-answer"
        refreshed = self.transport.post_json(
            "http://example.invalid/v1/chat/completions",
            headers={
                "X-Mem2-Stage": "answer",
                "X-Mem2-Cache-Profile": "exact-chat-v1",
                "X-Mem2-Cache-Action": "refresh",
            },
            payload={
                "model": cache.MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 65536,
            },
            timeout=1,
        )
        self.assertEqual(refreshed.header("X-Mem2-Cache-Status"), "miss")
        self.assertEqual(refreshed.header("X-Mem2-Cache-Action"), "refresh")
        self.assertEqual(refreshed.header("X-Mem2-Cache-Key-Sha256"), key_hex)
        self.assertEqual(
            refreshed.json()["choices"][0]["message"]["content"],
            "refreshed-answer",
        )

        self.restart()
        hit = self.chat()
        self.assertEqual(hit.header("X-Mem2-Cache-Status"), "hit")
        self.assertEqual(
            hit.json()["choices"][0]["message"]["content"],
            "refreshed-answer",
        )
        store = cache.llm_store(read_only=True)
        row = store.lookup(bytes.fromhex(key_hex))
        self.assertIsNotNone(row)
        self.assertEqual(row.upstream_id, "http://example.invalid/v1/chat/completions")
        self.assertEqual(row.provider_model, cache.MODEL)
        self.assertIsNotNone(row.orig_upstream_elapsed_ms)

        bad = self.transport.post_json(
            "http://example.invalid/v1/chat/completions",
            headers={
                "X-Mem2-Stage": "answer",
                "X-Mem2-Cache-Profile": "exact-chat-v1",
                "X-Mem2-Cache-Action": "bogus",
            },
            payload={
                "model": cache.MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 65536,
            },
            timeout=1,
        )
        self.assertEqual(bad.status_code, 400)
