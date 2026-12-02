from __future__ import annotations

import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from template.evaluation.model_access.common_call import CallPolicy
from template.evaluation.model_access.embedding_adapter import EmbeddingAdapter
from template.evaluation.model_access.llm_adapter import LLMAdapter
from template.evaluation.model_access.locomo_qa import LoCoMoQAFacade
from template.evaluation.model_access.llm_stage import LLMStage
from template.locomo.gateway_runtime import (
    LocomoGatewayRuntime,
    LocomoGatewaySettings,
)


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


class _FakeProvider:
    def __init__(self) -> None:
        self.chat_requests: list[dict[str, Any]] = []
        self.embedding_requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def _handler(self):
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                payload = json.loads(body)
                record = {
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                    "payload": payload,
                }
                if self.path.endswith("/embeddings"):
                    provider.embedding_requests.append(record)
                    response = {
                        "data": [
                            {"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}
                        ],
                        "usage": {"total_tokens": 3},
                    }
                else:
                    provider.chat_requests.append(record)
                    source_id = _source_id(payload)
                    content = json.dumps(
                        [
                            {
                                "content": "user lives in Hangzhou",
                                "source_id": source_id,
                            }
                        ]
                    )
                    response = {
                        "choices": [
                            {
                                "message": {"content": content},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 4,
                            "total_tokens": 14,
                        },
                    }
                encoded = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return Handler


def _source_id(payload: dict[str, Any]) -> str:
    for message in payload.get("messages", []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        match = re.search(
            r"\[ID:\s*([0-9a-f-]{36})\]",
            str(message.get("content", "")),
            flags=re.IGNORECASE,
        )
        if match:
            return match.group(1)
    return UUID_A


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _policy() -> CallPolicy:
    return CallPolicy(
        max_attempts=1,
        deadline_seconds=30.0,
        attempt_timeout_seconds=5.0,
        empty_output_max_attempts=1,
        backoff_seconds=(0.0,),
    )


class LocomoGatewayChainTests(unittest.TestCase):
    def test_cache_stages_and_embedding_cross_real_gateway_http(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        llm_key = root / "llm.keys"
        embedding_key = root / "embedding.keys"
        llm_key.write_text(
            "provider-llm-key-1\nprovider-llm-key-2\n"
            "provider-llm-key-3\nprovider-llm-key-4\n",
            encoding="utf-8",
        )
        embedding_key.write_text("provider-embedding-key\n", encoding="utf-8")
        os.chmod(llm_key, 0o600)
        os.chmod(embedding_key, 0o600)

        provider = _FakeProvider()
        provider.start()
        self.addCleanup(provider.close)
        settings = LocomoGatewaySettings.from_environment(
            {
                "LOCOMO_LLM_MODEL": "glm-5.3",
                "LOCOMO_EMBED_MODEL": "bge-m3",
                "LOCOMO_LLM_UPSTREAM_URL": provider.url,
                "LOCOMO_EMBED_UPSTREAM_URL": provider.url,
                "LOCOMO_LLM_KEY_FILE": str(llm_key),
                "LOCOMO_EMBED_KEY_FILE": str(embedding_key),
                "LOCOMO_LLM_GATEWAY_PORT": str(_free_port()),
                "LOCOMO_EMBED_GATEWAY_PORT": str(_free_port()),
                "LOCOMO_CACHE_PATH": str(root / "cache/locomo.sqlite3"),
                "LOCOMO_CACHE_MODE": "read-write-required",
            }
        )
        runtime = LocomoGatewayRuntime(
            settings=settings,
            runtime_dir=root / "runtime",
        )
        runtime.start()
        self.addCleanup(runtime.stop)
        audit_path = root / "model_access_api_audit.jsonl"

        extraction = LLMAdapter(
            stage=LLMStage.EXTRACT,
            model="glm-5.3",
            base_url=settings.llm_gateway_url + "/v1",
            api_key="mem2-extract",
            policy=_policy(),
            reasoning_effort="low",
            thinking_enabled=True,
            audit_file=audit_path,
        )
        first = extraction.chat_result([{"role": "user", "content": _extract_prompt(UUID_A)}])
        self.assertEqual(first.cache_status, "miss")
        self.assertEqual(len(provider.chat_requests), 1)
        _wait_for_cache_idle(runtime)

        warm = extraction.chat_result([{"role": "user", "content": _extract_prompt(UUID_A)}])
        self.assertEqual(warm.cache_status, "hit")
        self.assertIn(UUID_A, warm.content)
        self.assertEqual(len(provider.chat_requests), 1)

        phase = "generate"
        answer = LLMAdapter(
            stage=LLMStage.ANSWER,
            model="glm-5.3",
            base_url=settings.llm_gateway_url + "/v1",
            api_key="mem2-extract",
            policy=_policy(),
            reasoning_effort="low",
            thinking_enabled=True,
            audit_file=audit_path,
        )
        judge = LLMAdapter(
            stage=LLMStage.JUDGE,
            model="glm-5.3",
            base_url=settings.llm_gateway_url + "/v1",
            api_key="mem2-extract",
            policy=_policy(),
            reasoning_effort="low",
            thinking_enabled=True,
            audit_file=audit_path,
        )
        facade = LoCoMoQAFacade(
            answer=answer,
            judge=judge,
            phase_getter=lambda: phase,
        )
        facade.chat([{"role": "user", "content": "answer"}])
        phase = "validate"
        facade.chat([{"role": "user", "content": "judge"}])
        self.assertEqual(len(provider.chat_requests), 3)

        embedding = EmbeddingAdapter(
            model="bge-m3",
            base_url=settings.embedding_gateway_url + "/v1",
            api_key="mem2-local",
            dimension=4,
            max_batch_size=2,
            policy=_policy(),
            send_dimensions=False,
            audit_file=audit_path,
        )
        vectors = embedding.embed(["hello"])
        self.assertEqual(vectors, [[0.1, 0.2, 0.3, 0.4]])
        self.assertEqual(len(provider.embedding_requests), 1)

        metrics = runtime.collect_metrics()
        self.assertEqual(metrics["llm"]["upstream_requests"], 3)
        self.assertEqual(metrics["embedding"]["upstream_requests"], 1)
        self.assertEqual(metrics["llm"]["cache"]["hits"], 1)
        stages = {
            row["stage"]
            for row in (
                json.loads(line)
                for line in audit_path.read_text(encoding="utf-8").splitlines()
            )
        }
        self.assertTrue({"extract", "answer", "judge"}.issubset(stages))


def _extract_prompt(source_id: str) -> str:
    return (
        "observation_date: 2023-05-08\n"
        "---\n"
        f"[ID: {source_id}]\n"
        "[user]: I moved to Hangzhou.\n"
        "---"
    )


def _wait_for_cache_idle(runtime: LocomoGatewayRuntime) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        cache = runtime.collect_metrics()["llm"].get("cache", {})
        if cache.get("pending_writes") == 0 and cache.get("balanced") is True:
            return
        time.sleep(0.02)
    raise AssertionError("response cache writer did not drain")


if __name__ == "__main__":
    unittest.main()
