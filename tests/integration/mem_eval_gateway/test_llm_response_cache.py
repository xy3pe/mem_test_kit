"""Integration tests for LLM Gateway response caching and endpoint-agnostic cache keys."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import httpx

from mem_eval_gateway.config import load_llm_config
from mem_eval_gateway.llm_gateway import LLMGatewayRuntime, create_server
from mem_eval_gateway.runtime import GatewayRuntimeSettings
from tests.integration.mem_eval_gateway.support import FakeUpstream


def request_payload(text: str = "ID 1: memory", **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": "GLM-test",
        "messages": [
            {"role": "system", "content": "Extract memories."},
            {"role": "user", "content": text},
        ],
        "reasoning_effort": "high",
        "temperature": 0.0,
    }
    payload.update(overrides)
    return payload


def response_body(
    content: str | None = None,
    *,
    finish_reason: str = "stop",
) -> bytes:
    if content is None:
        content = json.dumps([{"content": "candidate", "source_id": "1"}])
    return json.dumps(
        {
            "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
            "usage": {"total_tokens": 9},
        }
    ).encode()


class LLMResponseCacheIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
        self.runtime: LLMGatewayRuntime | None = None
        self.server: Any = None
        self.thread: threading.Thread | None = None
        self.config_path = self.root / "llm-gateway.json"

    def start_runtime(
        self,
        mode: str = "read-write",
        *,
        primary_url: str | None = None,
    ) -> None:
        resolved_primary = primary_url or f"{self.upstream.url}/chat/completions"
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
                    "url": resolved_primary,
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
            "cache_path": str(self.root / "cache/exact-chat-v1/cache.sqlite3"),
            "cache_reader_connections": 2,
            "cache_writer_queue_size": 2048,
            "cache_zlib_level": 3,
            "cache_busy_timeout_ms": 5000,
            "cache_write_wait_seconds": 5,
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.runtime = LLMGatewayRuntime(
            GatewayRuntimeSettings(
                local_tokens=["mem-eval-extract", "mem-eval-qa"],
                config_path=self.config_path,
                state_file=self.root / "runtime/llm-state.json",
                audit_jsonl=self.root / "runtime/llm-audit.jsonl",
                loader=load_llm_config,
                default_timeout_seconds=5,
                watcher_interval_seconds=0.02,
            )
        )
        self.server = create_server(self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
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

    def post(
        self,
        payload_data: dict[str, Any],
        *,
        profile: str = "exact-chat-v1",
        cache_action: str | None = None,
    ) -> httpx.Response:
        headers = {
            "Authorization": "Bearer mem-eval-extract",
            "X-MemEval-Correlation-Id": "cache-test",
            "X-MemEval-Cache-Profile": profile,
            "X-MemEval-Request-Timeout-Ms": "5000",
        }
        if cache_action is not None:
            headers["X-MemEval-Cache-Action"] = cache_action
        return httpx.post(
            f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions",
            json=payload_data,
            headers=headers,
            timeout=6,
        )

    def wait_cache_idle(self) -> dict[str, Any]:
        assert self.runtime is not None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cache = self.runtime.snapshot()["cache"]
            if cache["pending_writes"] == 0 and cache["balanced"]:
                return cache
            time.sleep(0.01)
        self.fail(f"cache writer did not drain: {self.runtime.snapshot()['cache']}")

    def _read_audit_rows(self) -> list[dict[str, Any]]:
        text = (self.root / "runtime/llm-audit.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def test_hit_returns_untouched_body_and_skips_upstream_and_keys(self) -> None:
        self.start_runtime()
        assert self.runtime is not None
        expected = response_body()
        self.upstream.reply(200, raw_body=expected)

        first = self.post(request_payload())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["X-MemEval-Cache-Status"], "miss")
        self.assertEqual(len(self.upstream.requests), 1)
        self.wait_cache_idle()

        assert self.runtime.pool is not None
        lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        self.runtime.pool.mark_exhausted(lease.record)
        lease.release()
        lease = self.runtime.pool.acquire(max_inflight_per_key=10, timeout_seconds=0.1)
        self.runtime.pool.mark_exhausted(lease.record)
        lease.release()
        self.assertEqual(self.runtime.pool.snapshot()["active"], 0)

        second = self.post(request_payload())
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers["X-MemEval-Cache-Status"], "hit")
        self.assertEqual(second.headers["X-MemEval-Key-Id"], "")
        self.assertEqual(second.headers["X-MemEval-Key-State"], "cache")
        self.assertEqual(second.headers["X-MemEval-Scheduler-Reason"], "cache_hit")
        self.assertEqual(second.content, expected)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.runtime.snapshot()["upstream_requests"], 1)

    def test_cache_survives_switching_physical_upstream_url(self) -> None:
        """Switching upstream host/port/relay keeps hitting the same logical model cache key."""
        self.start_runtime("read-write")
        expected = response_body(content="endpoint-agnostic-answer")
        self.upstream.reply(200, raw_body=expected)

        first = self.post(request_payload())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["X-MemEval-Cache-Status"], "miss")
        first_key = first.headers["X-MemEval-Cache-Key-Sha256"]
        self.wait_cache_idle()
        self.stop_runtime()

        alternate_upstream = FakeUpstream()
        alternate_upstream.start()
        self.addCleanup(alternate_upstream.close)
        alternate_upstream.reply(200, raw_body=response_body(content="should-not-be-called"))

        self.start_runtime("read-only", primary_url=f"{alternate_upstream.url}/chat/completions")
        second = self.post(request_payload())
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers["X-MemEval-Cache-Status"], "hit")
        self.assertEqual(second.headers["X-MemEval-Cache-Key-Sha256"], first_key)
        self.assertEqual(second.content, expected)
        self.assertEqual(alternate_upstream.requests, [])

        audit_rows = self._read_audit_rows()
        hit_rows = [row for row in audit_rows if row.get("event") == "proxy_cache_hit"]
        self.assertEqual(
            hit_rows[-1]["cached_upstream_url"], f"{self.upstream.url}/chat/completions"
        )
        self.assertEqual(hit_rows[-1]["logical_model_id"], "glm-test")

    def test_changed_model_misses_and_response_is_still_forwarded(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=response_body())
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.wait_cache_idle()

        changed = self.post(request_payload(model="other-model"))
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.headers["X-MemEval-Cache-Status"], "miss")
        self.assertEqual(len(self.upstream.requests), 2)

    def test_read_only_never_writes(self) -> None:
        self.start_runtime("read-only")
        assert self.runtime is not None
        self.upstream.reply(200, raw_body=response_body())
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.runtime.snapshot()["cache"]["write_eligible"], 0)

    def test_invalid_response_is_not_written_and_audited_as_rejected(self) -> None:
        self.start_runtime()
        assert self.runtime is not None
        self.upstream.reply(
            200,
            raw_body=response_body(content="truncated", finish_reason="length"),
        )
        first = self.post(request_payload())
        self.assertEqual(first.status_code, 200)
        second = self.post(request_payload())
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.runtime.snapshot()["cache"]["write_eligible"], 0)

        audit_rows = self._read_audit_rows()
        proxy_rows = [row for row in audit_rows if row.get("event") == "proxy_request"]
        self.assertEqual(len(proxy_rows), 2)
        self.assertEqual(proxy_rows[0].get("cache_write_rejected"), "response_finish_reason_length")

    def test_legacy_profiles_return_http_400_even_in_bypass_mode(self) -> None:
        for mode in ("read-write", "bypass"):
            self.stop_runtime()
            self.start_runtime(mode)
            for legacy_profile in (
                "extract-v1",
                "schema-extract-v1",
                "dedup-single-v1",
                "dedup-batch-v1",
            ):
                with self.subTest(mode=mode, profile=legacy_profile):
                    resp = self.post(request_payload(), profile=legacy_profile)
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn("unknown_cache_profile", resp.text)

    def test_required_mode_completes_when_invalid_response_is_rejected(self) -> None:
        self.start_runtime("read-write-required")
        assert self.runtime is not None
        self.upstream.reply(
            200,
            raw_body=response_body(content="truncated", finish_reason="length"),
        )
        resp = self.post(request_payload())
        self.assertEqual(resp.status_code, 200)
        cache = self.runtime.snapshot()["cache"]
        self.assertEqual(cache["write_eligible"], 0)
        self.assertTrue(cache["complete"])

    def test_database_survives_gateway_restart(self) -> None:
        self.start_runtime()
        expected = response_body()
        self.upstream.reply(200, raw_body=expected)
        self.assertEqual(self.post(request_payload()).status_code, 200)
        self.wait_cache_idle()
        self.stop_runtime()

        self.start_runtime("read-only")
        response = self.post(request_payload())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-MemEval-Cache-Status"], "hit")
        self.assertEqual(response.content, expected)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_empty_profile_bypasses_cache(self) -> None:
        self.start_runtime()
        self.upstream.reply(200, raw_body=response_body())
        first = self.post(request_payload(), profile="")
        second = self.post(request_payload(), profile="")
        self.assertEqual(first.headers["X-MemEval-Cache-Status"], "bypass")
        self.assertEqual(second.headers["X-MemEval-Cache-Status"], "bypass")
        self.assertEqual(len(self.upstream.requests), 2)

    def test_cache_configuration_is_immutable_after_startup(self) -> None:
        self.start_runtime("bypass")
        assert self.runtime is not None
        self.assertEqual(self.runtime.health()["revision"], 1)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["revision"] = 2
        cfg["cache_mode"] = "read-write"
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.runtime.watcher.reload_failures:
                break
            time.sleep(0.01)
        else:
            self.fail("immutable cache config reload was not rejected")
        assert self.runtime.watcher.last_error is not None
        self.assertIn("cache configuration is immutable", self.runtime.watcher.last_error)
        self.assertEqual(self.runtime.health()["revision"], 1)
        self.assertEqual(self.runtime.snapshot()["policy"]["cache_mode"], "bypass")
        self.assertIsNone(self.runtime.response_cache)

    def test_cache_action_refresh_replaces_dirty_row_and_readonly_downgrades(self) -> None:
        self.start_runtime("read-write")
        assert self.runtime is not None
        dirty_body = response_body(content="corrupt-not-json")
        clean_body = response_body(content='[{"content":"healed"}]')
        self.upstream.reply(200, raw_body=dirty_body)

        first = self.post(request_payload())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["X-MemEval-Cache-Status"], "miss")
        self.assertEqual(first.headers["X-MemEval-Cache-Action"], "default")
        key_hex = first.headers["X-MemEval-Cache-Key-Sha256"]
        self.assertEqual(len(key_hex), 64)
        self.wait_cache_idle()

        second = self.post(request_payload())
        self.assertEqual(second.headers["X-MemEval-Cache-Status"], "hit")
        self.assertEqual(second.content, dirty_body)
        self.assertEqual(len(self.upstream.requests), 1)

        bad = self.post(request_payload(), cache_action="nuke")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("invalid_cache_action", bad.text)

        self.upstream.reply(200, raw_body=clean_body)
        refreshed = self.post(request_payload(), cache_action="refresh")
        self.assertEqual(refreshed.status_code, 200)
        self.assertEqual(refreshed.headers["X-MemEval-Cache-Status"], "miss")
        self.assertEqual(refreshed.headers["X-MemEval-Cache-Action"], "refresh")
        self.assertEqual(refreshed.headers["X-MemEval-Cache-Key-Sha256"], key_hex)
        self.assertEqual(refreshed.content, clean_body)
        self.assertEqual(len(self.upstream.requests), 2)
        cache_snap = self.wait_cache_idle()
        self.assertEqual(cache_snap["refreshes"], 1)
        self.assertEqual(cache_snap["write_replaced"], 1)
        self.assertTrue(cache_snap["balanced"])

        fourth = self.post(request_payload())
        self.assertEqual(fourth.headers["X-MemEval-Cache-Status"], "hit")
        self.assertEqual(fourth.content, clean_body)
        self.assertEqual(len(self.upstream.requests), 2)
        audit_rows = self._read_audit_rows()
        hit_rows = [row for row in audit_rows if row.get("event") == "proxy_cache_hit"]
        self.assertEqual(hit_rows[-1]["cached_upstream_id"], "primary")
        self.assertEqual(hit_rows[-1]["cached_provider_model"], "GLM-test")
        self.assertIsNotNone(hit_rows[-1]["cached_orig_upstream_elapsed_ms"])
        self.assertEqual(hit_rows[-1]["cache_key_sha256"], key_hex)
        refresh_rows = [
            row
            for row in audit_rows
            if row.get("event") == "proxy_request" and row.get("cache_action") == "refresh"
        ]
        self.assertEqual(len(refresh_rows), 1)

        bypass_body = response_body(content='[{"content":"bypassed"}]')
        self.upstream.reply(200, raw_body=bypass_body)
        bypassed = self.post(request_payload(), cache_action="bypass")
        self.assertEqual(bypassed.headers["X-MemEval-Cache-Status"], "bypass")
        self.assertEqual(bypassed.headers["X-MemEval-Cache-Action"], "bypass")
        self.assertEqual(bypassed.content, bypass_body)
        self.assertEqual(len(self.upstream.requests), 3)

        self.stop_runtime()
        self.start_runtime("read-only")
        assert self.runtime is not None
        ro_fresh_body = response_body(content='[{"content":"ro-fresh"}]')
        self.upstream.reply(200, raw_body=ro_fresh_body)
        ro_resp = self.post(request_payload(), cache_action="refresh")
        self.assertEqual(ro_resp.status_code, 200)
        self.assertEqual(ro_resp.headers["X-MemEval-Cache-Status"], "bypass")
        self.assertEqual(ro_resp.headers["X-MemEval-Cache-Action"], "refresh")
        self.assertEqual(ro_resp.content, ro_fresh_body)
        still_clean = self.post(request_payload())
        self.assertEqual(still_clean.headers["X-MemEval-Cache-Status"], "hit")
        self.assertEqual(still_clean.content, clean_body)
        self.assertEqual(
            self.runtime.snapshot()["policy"]["unversioned_canonical_models"],
            ["glm-test", "other-model"],
        )
        audit_all = self._read_audit_rows()
        anchor_warnings = [
            row for row in audit_all if row.get("event") == "config_canonical_model_anchor_warning"
        ]
        self.assertTrue(anchor_warnings)
        self.assertEqual(
            anchor_warnings[-1]["unversioned_canonical_models"],
            ["glm-test", "other-model"],
        )


if __name__ == "__main__":
    unittest.main()
