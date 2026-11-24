import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

from template.gateway.config import load_llm_config
from template.gateway.llm_gateway import LLMGatewayRuntime, create_server
from tests.integration.gateway.support import FakeUpstream


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
UUID_UNKNOWN = "33333333-3333-4333-8333-333333333333"


def request_payload(source_id=UUID_A, *, model="GLM-test"):
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": "Extract memories."},
            {
                "role": "user",
                "content": (
                    "observation_date: 2026-01-01\n"
                    f"---\n[ID: {source_id}]\nmemory content\n---"
                ),
            },
        ],
        "reasoning_effort": "high",
        "temperature": 0.0,
    }


def response_body(source_id=UUID_A, *, finish_reason="stop"):
    content = json.dumps(
        [{"content": "candidate", "source_id": source_id}],
        ensure_ascii=False,
    )
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {"total_tokens": 4},
        },
        ensure_ascii=False,
    ).encode()


def schema_request_payload(source_id=UUID_A):
    return {
        "model": "GLM-test",
        "messages": [
            {
                "role": "system",
                "content": "Extract schema properties and return source_unit_ids.",
            },
            {
                "role": "user",
                "content": (
                    "[message_index=0]\n"
                    f"[unit_id={source_id}]\n"
                    "Mia moved from Beijing to Hangzhou."
                ),
            },
        ],
        "temperature": 0.0,
    }


def schema_response_body(source_id=UUID_A):
    content = json.dumps(
        {
            "entities": [
                {
                    "name": "Mia",
                    "properties": [
                        {
                            "property_name": "location_event",
                            "value": "Mia moved from Beijing to Hangzhou.",
                            "source_unit_ids": [source_id],
                        }
                    ],
                }
            ]
        },
        ensure_ascii=False,
    )
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 4},
        },
        ensure_ascii=False,
    ).encode()


class LLMResponseCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "runtime/llm-gateway.json"
        self.config_path.parent.mkdir(parents=True)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.runtime = None
        self.server = None
        self.thread = None

    def start_runtime(self, mode="read-write") -> None:
        config = {
            "schema_version": 3,
            "revision": 1,
            "model_routes": {
                "GLM-test": "glm-test",
                "other-model": "other-model",
            },
            "upstreams": [
                {
                    "id": "primary",
                    "url": f"{self.upstream.url}/chat/completions",
                    "model": "GLM-test",
                    "canonical_model_id": "glm-test",
                    "request_timeout_seconds": 60,
                },
                {
                    "id": "other",
                    "url": f"{self.upstream.url}/chat/completions",
                    "model": "other-model",
                    "canonical_model_id": "other-model",
                    "request_timeout_seconds": 60,
                },
            ],
            "credentials": [
                {
                    "id": "key-a",
                    "api_key": "key-a",
                    "upstream_id": "primary",
                    "max_inflight": 10,
                },
                {
                    "id": "key-b",
                    "api_key": "key-b",
                    "upstream_id": "other",
                    "max_inflight": 10,
                },
            ],
            "max_upstream_concurrency": 20,
            "rpm_limit": 60,
            "rate_limit_cooldown_seconds": 60,
            "request_timeout_seconds": 60,
            "quota_reset_time": "00:00",
            "quota_reset_timezone": "Asia/Shanghai",
            "quota_fallback_probe_interval_seconds": 3600,
            "cache_mode": mode,
            "cache_path": str(self.root / "cache/extract-v1/cache.sqlite3"),
            "cache_reader_connections": 2,
            "cache_writer_queue_size": 2048,
            "cache_zlib_level": 3,
            "cache_busy_timeout_ms": 5000,
            "cache_write_wait_seconds": 5,
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.runtime = LLMGatewayRuntime(
            local_tokens=["mem2-extract", "mem2-qa"],
            config_path=self.config_path,
            state_file=self.root / "runtime/llm-state.json",
            audit_jsonl=self.root / "runtime/llm-audit.jsonl",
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

    def stop_runtime(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)
        if self.runtime is not None:
            self.runtime.close()
        self.runtime = None
        self.server = None
        self.thread = None

    def tearDown(self) -> None:
        self.stop_runtime()

    def post(self, payload, *, profile="extract-v1"):
        return httpx.post(
            f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions",
            json=payload,
            headers={
                "Authorization": "Bearer mem2-extract",
                "X-Mem2-Correlation-Id": "cache-test",
                "X-Mem2-Cache-Profile": profile,
                "X-Mem2-Request-Timeout-Ms": "5000",
            },
            timeout=6,
        )

    def wait_cache_idle(self) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cache = self.runtime.snapshot()["cache"]
            if cache["pending_writes"] == 0 and cache["balanced"]:
                return cache
            time.sleep(0.01)
        self.fail(f"cache writer did not drain: {self.runtime.snapshot()['cache']}")

    def test_hit_restores_new_uuid_and_skips_upstream_and_keys(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=response_body(UUID_A))

        first = self.post(request_payload(UUID_A))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["X-Mem2-Cache-Status"], "miss")
        self.assertEqual(len(self.upstream.requests), 1)
        self.wait_cache_idle()

        lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        self.runtime.pool.mark_exhausted(lease.record)
        lease.release()
        lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        self.runtime.pool.mark_exhausted(lease.record)
        lease.release()
        self.assertEqual(self.runtime.pool.snapshot()["active"], 0)

        second = self.post(request_payload(UUID_B))
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers["X-Mem2-Cache-Status"], "hit")
        self.assertEqual(second.headers["X-Mem2-Key-Id"], "")
        self.assertEqual(second.headers["X-Mem2-Key-State"], "cache")
        self.assertEqual(second.headers["X-Mem2-Scheduler-Reason"], "cache_hit")
        self.assertIn(UUID_B.encode(), second.content)
        self.assertNotIn(UUID_A.encode(), second.content)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.runtime.snapshot()["upstream_requests"], 1)

    def test_changed_model_misses_and_response_is_still_forwarded(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=response_body(UUID_A))
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.wait_cache_idle()

        changed = self.post(request_payload(model="other-model"))
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.headers["X-Mem2-Cache-Status"], "miss")
        self.assertEqual(len(self.upstream.requests), 2)

    def test_read_only_never_writes(self) -> None:
        self.start_runtime("read-only")
        self.upstream.reply(200, raw_body=response_body(UUID_A))
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.runtime.snapshot()["cache"]["write_eligible"], 0)

    def test_invalid_source_response_is_not_written(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=response_body(UUID_UNKNOWN))
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.assertEqual(len(self.upstream.requests), 2)
        cache = self.runtime.snapshot()["cache"]
        self.assertEqual(cache["write_eligible"], 0)

    def test_database_survives_gateway_restart(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=response_body(UUID_A))
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.wait_cache_idle()
        self.stop_runtime()

        self.start_runtime("read-only")
        response = self.post(request_payload(UUID_B))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Mem2-Cache-Status"], "hit")
        self.assertIn(UUID_B.encode(), response.content)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_empty_profile_bypasses_cache(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=response_body(UUID_A))
        first = self.post(request_payload(), profile="")
        second = self.post(request_payload(), profile="")
        self.assertEqual(first.headers["X-Mem2-Cache-Status"], "bypass")
        self.assertEqual(second.headers["X-Mem2-Cache-Status"], "bypass")
        self.assertEqual(len(self.upstream.requests), 2)

    def test_cache_configuration_is_immutable_after_startup(self) -> None:
        self.start_runtime("bypass")
        self.assertEqual(self.runtime.health()["revision"], 1)
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["revision"] = 2
        config["cache_mode"] = "read-write"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.runtime.watcher.reload_failures:
                break
            time.sleep(0.01)
        else:
            self.fail("immutable cache config reload was not rejected")
        self.assertIn("cache configuration is immutable", self.runtime.watcher.last_error)
        self.assertEqual(self.runtime.health()["revision"], 1)
        self.assertEqual(self.runtime.snapshot()["policy"]["cache_mode"], "bypass")
        self.assertIsNone(self.runtime.response_cache)

    def test_schema_profile_hit_restores_current_uuid_and_skips_upstream(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=schema_response_body(UUID_A))

        first = self.post(
            schema_request_payload(UUID_A), profile="schema-extract-v1"
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["X-Mem2-Cache-Status"], "miss")
        self.assertEqual(len(self.upstream.requests), 1)
        self.wait_cache_idle()

        second = self.post(
            schema_request_payload(UUID_B), profile="schema-extract-v1"
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers["X-Mem2-Cache-Status"], "hit")
        self.assertEqual(second.headers["X-Mem2-Key-State"], "cache")
        self.assertIn(UUID_B.encode(), second.content)
        self.assertNotIn(UUID_A.encode(), second.content)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_exact_chat_profile_cache_hit_skips_upstream(self) -> None:
        self.start_runtime()
        payload = {
            "model": "GLM-test",
            "messages": [{"role": "user", "content": "plain question"}],
            "temperature": 0.0,
        }
        response = {
            "choices": [
                {
                    "message": {"content": "plain answer"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 7},
        }
        self.upstream.reply(200, response)

        first = self.post(payload, profile="exact-chat-v1")
        self.assertEqual(first.headers["X-Mem2-Cache-Status"], "miss")
        self.wait_cache_idle()
        second = self.post(payload, profile="exact-chat-v1")

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers["X-Mem2-Cache-Status"], "hit")
        self.assertEqual(second.json(), response)
        self.assertEqual(len(self.upstream.requests), 1)


if __name__ == "__main__":
    unittest.main()
