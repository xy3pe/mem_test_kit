"""Integration tests for RerankGatewayRuntime."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

import httpx

from mem_eval_gateway.config import load_embedding_config
from mem_eval_gateway.rerank_gateway import RerankGatewayRuntime, create_server
from mem_eval_gateway.runtime import GatewayRuntimeSettings
from tests.integration.mem_eval_gateway.support import FakeUpstream


def config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "revision": 1,
        "api_keys": ["rerank-a"],
        "max_upstream_concurrency": 8,
        "max_inflight_per_key": 8,
        "rpm_limit": 120,
        "tpm_limit": 500000,
        "rate_limit_scope": "per_token",
        "rate_limit_cooldown_seconds": 30,
    }


class RerankGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        config_path = self.root / "rerank-gateway.json"
        config_path.write_text(json.dumps(config()), encoding="utf-8")
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.runtime = RerankGatewayRuntime(
            GatewayRuntimeSettings(
                upstream_url=f"{self.upstream.url}/rerank",
                local_tokens=["rerank-local"],
                config_path=config_path,
                state_file=self.root / "state.json",
                audit_jsonl=self.root / "audit.jsonl",
                loader=load_embedding_config,
                default_timeout_seconds=5,
                watcher_interval_seconds=0.02,
            )
        )
        self.server = create_server(self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/rerank"

    def _close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.close()

    def test_forwards_rerank_payload_once_with_upstream_key(self) -> None:
        self.upstream.reply(200, {"results": [{"index": 0, "relevance_score": 0.9}]})
        payload = json.dumps(
            {
                "model": "BAAI/bge-reranker-v2-m3",
                "query": "memory",
                "documents": ["alpha", "beta"],
                "top_n": 2,
            }
        ).encode()
        response = httpx.post(
            self.url,
            content=payload,
            headers={
                "Authorization": "Bearer rerank-local",
                "Content-Type": "application/json",
                "X-MemEval-Request-Timeout-Ms": "5000",
            },
            timeout=6,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.upstream.requests), 1)
        forwarded = self.upstream.requests[0]
        self.assertEqual(forwarded["body"], payload)
        self.assertEqual(forwarded["headers"]["Authorization"], "Bearer rerank-a")

    def test_malformed_request_is_rejected_before_upstream(self) -> None:
        response = httpx.post(
            self.url,
            content=b'{"query":"q","documents":[1]}',
            headers={
                "Authorization": "Bearer rerank-local",
                "Content-Type": "application/json",
            },
            timeout=6,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_rerank_documents")
        self.assertEqual(self.upstream.requests, [])


if __name__ == "__main__":
    unittest.main()
