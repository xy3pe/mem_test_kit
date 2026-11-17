import json
import tempfile
import threading
import unittest
from pathlib import Path

from template.evaluation.model_access.common_call import CallPolicy
from template.evaluation.model_access.llm_adapter import LLMAdapter
from template.evaluation.model_access.llm_stage import LLMStage
from template.gateway.config import load_llm_config
from template.gateway.llm_gateway import LLMGatewayRuntime, create_server
from tests.integration.gateway.support import FakeUpstream


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
PLACEHOLDER = "__MEM2_SOURCE_000001__"


def response_content() -> str:
    return json.dumps(
        [{"content": "candidate", "source_id": PLACEHOLDER, "confidence": 1.0}]
    )


def response_body() -> bytes:
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"content": response_content()},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 4},
        }
    ).encode()


class ExtractionSourceIdCacheIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.upstream.reply(200, raw_body=response_body())
        self.addCleanup(self.upstream.close)
        self.runtime = None
        self.server = None
        self.thread = None

    def start_gateway(self) -> None:
        config_path = self.root / "llm-gateway.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "revision": 1,
                    "model_routes": {"Qwen3.8-Flash": "qwen3.8-flash"},
                    "upstreams": [
                        {
                            "id": "primary",
                            "url": f"{self.upstream.url}/chat/completions",
                            "model": "Qwen3.8-Flash",
                            "canonical_model_id": "qwen3.8-flash",
                            "request_timeout_seconds": 60,
                        }
                    ],
                    "credentials": [
                        {
                            "id": "key-a",
                            "api_key": "key-a",
                            "upstream_id": "primary",
                            "max_inflight": 10,
                        }
                    ],
                    "max_upstream_concurrency": 10,
                    "rpm_limit": 60,
                    "rate_limit_cooldown_seconds": 60,
                    "request_timeout_seconds": 60,
                    "quota_reset_time": "00:00",
                    "quota_reset_timezone": "Asia/Shanghai",
                    "quota_fallback_probe_interval_seconds": 3600,
                    "cache_mode": "read-write",
                    "cache_path": str(self.root / "cache/cache.sqlite3"),
                    "cache_reader_connections": 2,
                    "cache_writer_queue_size": 128,
                    "cache_zlib_level": 3,
                    "cache_busy_timeout_ms": 5000,
                    "cache_write_wait_seconds": 5,
                }
            ),
            encoding="utf-8",
        )
        self.runtime = LLMGatewayRuntime(
            local_tokens=["mem2-extract"],
            config_path=config_path,
            state_file=self.root / "llm-state.json",
            audit_jsonl=self.root / "llm-audit.jsonl",
            loader=load_llm_config,
            default_timeout_seconds=5,
            watcher_interval_seconds=0.02,
        )
        self.server = create_server(self.runtime)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            daemon=True,
        )
        self.thread.start()

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)
        if self.runtime is not None:
            self.runtime.close()

    def adapter(self) -> LLMAdapter:
        return LLMAdapter(
            stage=LLMStage.EXTRACT,
            model="Qwen3.8-Flash",
            base_url=f"http://127.0.0.1:{self.server.server_port}/v1",
            api_key="mem2-extract",
            policy=CallPolicy(
                max_attempts=2,
                deadline_seconds=60,
                attempt_timeout_seconds=10,
                empty_output_max_attempts=1,
                backoff_seconds=(0,),
            ),
            thinking_enabled=False,
            normalize_extract_source_ids=True,
            transport=None,
        )

    def prompt(self, source_id: str) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": "Extract memories."},
            {"role": "user", "content": f"[ID: {source_id}]\nmemory"},
        ]

    def test_second_run_uuid_hits_cache_and_is_restored(self) -> None:
        self.start_gateway()
        first = self.adapter().chat(self.prompt(UUID_A))
        second = self.adapter().chat(self.prompt(UUID_B))

        self.assertIn(UUID_A, first)
        self.assertIn(UUID_B, second)
        self.assertNotIn(PLACEHOLDER, second)
        self.assertEqual(len(self.upstream.requests), 1)
        upstream_body = self.upstream.requests[0]["body"].decode()
        self.assertIn(PLACEHOLDER, upstream_body)
        self.assertNotIn(UUID_A, upstream_body)


if __name__ == "__main__":
    unittest.main()
