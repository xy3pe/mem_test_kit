"""Integration tests for EmbeddingGatewayRuntime."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

import httpx

from mem_eval_gateway.config import load_embedding_config
from mem_eval_gateway.embedding_gateway import EmbeddingGatewayRuntime, create_server
from mem_eval_gateway.runtime import GatewayRuntimeSettings
from tests.integration.mem_eval_gateway.support import FakeUpstream


def config(revision: int = 1) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "revision": revision,
        "api_keys": ["embed-a", "embed-b"],
        "max_upstream_concurrency": 128,
        "max_inflight_per_key": 128,
        "rpm_limit": 2000,
        "tpm_limit": 500000,
        "rate_limit_scope": "per_token",
        "rate_limit_cooldown_seconds": 30,
    }


class EmbeddingGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "embedding-gateway.json"
        self.config_path.write_text(json.dumps(config()), encoding="utf-8")
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.runtime = EmbeddingGatewayRuntime(
            GatewayRuntimeSettings(
                upstream_url=f"{self.upstream.url}/embeddings",
                local_tokens=["mem-eval-local"],
                config_path=self.config_path,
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
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def _close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.close()

    def post(self, payload: bytes) -> httpx.Response:
        return httpx.post(
            f"{self.url}/v1/embeddings",
            content=payload,
            headers={
                "Authorization": "Bearer mem-eval-local",
                "Content-Type": "application/json",
                "X-MemEval-Request-Timeout-Ms": "5000",
            },
            timeout=6,
        )

    def test_estimates_tokens_without_rewriting_payload(self) -> None:
        self.upstream.reply(
            200,
            {"data": [{"embedding": [1, 2, 3]}], "usage": {"total_tokens": 12}},
        )
        payload = b'{"model":"bge-m3","input":["hello world"],"encoding_format":"float"}'
        response = self.post(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.upstream.requests[0]["body"], payload)
        rate = self.runtime.snapshot()["rate_limit"]
        self.assertEqual(sum(item["used_tokens"] for item in rate.values()), 12)

    def test_429_cools_but_does_not_enter_quota_recovery(self) -> None:
        self.upstream.reply(
            429,
            {"code": 50609, "message": "TPM limit reached", "data": ""},
        )
        response = self.post(b'{"input":["hello"]}')
        self.assertEqual(response.status_code, 429)
        assert self.runtime.pool is not None
        snapshot = self.runtime.pool.snapshot()
        self.assertEqual(snapshot["cooling"], 1)
        self.assertEqual(snapshot["quota_exceeded"], 0)
        events = [
            json.loads(line)["event"]
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("upstream_key_rate_limited", events)

    def test_non_success_audit_records_complete_upstream_error_body(self) -> None:
        payload = b'{"model":"bge-m3","input":["hello"]}'
        body = (
            b'{\n  "code": 20015,\n  "message": "parameter invalid: bad value",\n  "data": null\n}'
        )
        self.upstream.reply(400, raw_body=body)
        response = self.post(payload)
        self.assertEqual(response.status_code, 400)
        rows = [
            json.loads(line)
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        request_row = next(row for row in rows if row["event"] == "proxy_request")
        self.assertEqual(request_row["upstream_error_body"], body.decode())
        self.assertEqual(request_row["upstream_request_body"], payload.decode())

    def test_auth_failure_exhausts_key_and_malformed_input_is_local_400(self) -> None:
        self.upstream.reply(403, {"response": "Forbidden"})
        response = self.post(b'{"input":["hello"]}')
        self.assertEqual(response.status_code, 403)
        assert self.runtime.pool is not None
        self.assertEqual(self.runtime.pool.snapshot()["exhausted"], 1)
        events = [
            json.loads(line)["event"]
            for line in (self.root / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("upstream_key_auth_failure", events)
        before = len(self.upstream.requests)
        malformed = self.post(b'{"input":[123]}')
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json()["error"]["code"], "invalid_embedding_input")
        self.assertEqual(len(self.upstream.requests), before)


if __name__ == "__main__":
    unittest.main()
