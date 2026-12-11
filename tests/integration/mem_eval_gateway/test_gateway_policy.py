"""Integration tests for Gateway operational policy controls (publish, status, scale, drain)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from mem_eval_gateway.config import (
    ConfigError,
    drain_gateways,
    gateway_status,
    load_gateway_manifest,
    load_llm_config,
    publish_provider_config,
    scale_provider_concurrency,
    wait_for_revision,
)
from mem_eval_gateway.llm_gateway import LLMGatewayRuntime, create_server
from mem_eval_gateway.runtime import GatewayRuntimeSettings
from tests.integration.mem_eval_gateway.support import FakeUpstream


def llm_config(revision: int) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "revision": revision,
        "model_routes": {"test-model": "test-model-v1"},
        "upstreams": [
            {
                "id": "primary",
                "url": "http://127.0.0.1:1/v1/chat/completions",
                "model": "test-model",
                "canonical_model_id": "test-model-v1",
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
        "max_upstream_concurrency": 20,
        "rpm_limit": 60,
        "rate_limit_cooldown_seconds": 60,
        "request_timeout_seconds": 60,
        "quota_reset_time": "00:00",
        "quota_reset_timezone": "Asia/Shanghai",
        "quota_fallback_probe_interval_seconds": 3600,
        "cache_mode": "bypass",
        "cache_path": "/tmp/mem-eval-policy-cache.sqlite3",
        "cache_reader_connections": 2,
        "cache_writer_queue_size": 2048,
        "cache_zlib_level": 3,
        "cache_busy_timeout_ms": 5000,
        "cache_write_wait_seconds": 5,
    }


class GatewayPolicyControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "runtime/llm-gateway.json"
        self.config_path.parent.mkdir(parents=True)
        self.config_path.write_text(json.dumps(llm_config(1)), encoding="utf-8")
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.close)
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
        self.addCleanup(self._close)
        self.manifest = self.root / "runtime/gateway-manifest.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "providers": {
                        "llm": {
                            "config_file": str(self.config_path),
                            "url": f"http://127.0.0.1:{self.server.server_port}",
                            "pid_file": str(self.root / "runtime/llm.pid"),
                            "log_file": str(self.root / "runtime/llm.log"),
                            "local_tokens": ["mem-eval-extract", "mem-eval-qa"],
                        },
                        "embedding": {
                            "config_file": str(self.root / "runtime/embedding.json"),
                            "url": "http://127.0.0.1:1",
                            "pid_file": str(self.root / "runtime/embedding.pid"),
                            "log_file": str(self.root / "runtime/embedding.log"),
                            "local_tokens": ["mem-eval-local"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

    def _close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.close()

    def test_config_publish_waits_for_revision_and_drain_is_visible(self) -> None:
        providers = load_gateway_manifest(self.manifest)
        candidate = self.root / "candidate.json"
        candidate.write_text(json.dumps(llm_config(2)), encoding="utf-8")

        revision, _raw = publish_provider_config(providers["llm"], candidate)
        self.assertEqual(revision, 2)
        health = wait_for_revision(providers["llm"], revision, timeout_seconds=3.0)
        self.assertEqual(health["revision"], 2)
        self.assertEqual(self.runtime.health()["revision"], 2)

        status = gateway_status(providers, ("llm",))
        self.assertEqual(status["llm"]["health"]["revision"], 2)

        drained = drain_gateways(providers, ("llm",), timeout_seconds=1.0)
        self.assertTrue(drained["llm"]["ok"])
        self.assertTrue(self.runtime.health()["draining"])

    def test_non_increasing_revision_is_rejected_without_publish(self) -> None:
        providers = load_gateway_manifest(self.manifest)
        before = self.config_path.read_bytes()
        candidate = self.root / "candidate.json"
        candidate.write_text(json.dumps(llm_config(1)), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "revision must increase"):
            publish_provider_config(providers["llm"], candidate)
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_scale_hot_updates_global_concurrency_and_revision(self) -> None:
        providers = load_gateway_manifest(self.manifest)
        revision, payload = scale_provider_concurrency(providers["llm"], 7)
        self.assertEqual(revision, 2)
        self.assertEqual(payload["max_upstream_concurrency"], 7)
        wait_for_revision(providers["llm"], 2, timeout_seconds=3.0)
        self.assertEqual(self.runtime.health()["revision"], 2)
        self.assertEqual(self.runtime.snapshot()["concurrency"]["limit"], 7)

    def test_scale_rejects_non_positive_concurrency(self) -> None:
        providers = load_gateway_manifest(self.manifest)
        before = self.config_path.read_bytes()
        with self.assertRaisesRegex(ConfigError, "must be positive"):
            scale_provider_concurrency(providers["llm"], 0)
        self.assertEqual(self.config_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
