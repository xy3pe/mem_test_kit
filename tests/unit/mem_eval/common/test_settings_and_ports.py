"""Offline unit tests for layered AppSettings and Port protocol conformance."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mem_eval.common.errors import ConfigError
from mem_eval.common.ports import (
    ArtifactStorePort,
    GatewayClient,
    RunStorePort,
    SUTAdapter,
)
from mem_eval.common.settings import load_app_settings, parse_env_file
from tests.conftest import (
    FakeGatewayClient,
    FakeSUTAdapter,
    InMemoryArtifactStore,
    InMemoryRunStore,
)


class SettingsAndPortsTests(unittest.TestCase):
    """Verify CLI > env > local.env > defaults precedence, fail-fast validation, and fakes."""

    def test_layered_precedence_and_redacted_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "local.env"
            env_file.write_text(
                'export API_BASE="https://from-file.invalid/v1"\n'
                'export API_KEY="sk-should-not-be-parsed-from-file"\n'
                'export MINI8_WORKERS="16"\n'
                'export MINI8_CACHE_MODEL_ID="logical-v1"\n',
                encoding="utf-8",
            )
            parsed = parse_env_file(env_file)
            self.assertNotIn("API_KEY", parsed)
            self.assertEqual(parsed["API_BASE"], "https://from-file.invalid/v1")

            settings = load_app_settings(
                cli_overrides={"MINI8_WORKERS": "32"},
                env={"MINI8_LLM_RPM": "60"},
                env_file=env_file,
                defaults={"MINI8_BACKEND_MODE": "ephemeral-docker"},
            )
            self.assertEqual(settings.runtime.workers, 32)
            self.assertEqual(settings.sources["MINI8_WORKERS"], "cli")
            self.assertEqual(settings.runtime.llm_rpm, 60.0)
            self.assertEqual(settings.sources["MINI8_LLM_RPM"], "env")
            self.assertEqual(settings.endpoints.api_base, "https://from-file.invalid/v1")
            self.assertEqual(settings.sources["API_BASE"], "file")
            self.assertEqual(settings.runtime.backend_mode, "ephemeral-docker")
            self.assertEqual(settings.sources["MINI8_BACKEND_MODE"], "default")
            self.assertEqual(settings.cache.llm_logical_model_id, "logical-v1")

            summary = settings.redacted_summary()
            self.assertEqual(summary["runtime"]["workers"], 32)
            self.assertEqual(summary["sources"]["API_BASE"], "file")

    def test_fail_fast_validation_rejects_invalid_values(self) -> None:
        with self.assertRaises(ConfigError):
            load_app_settings(cli_overrides={"API_BASE": "ftp://bad.invalid"})
        with self.assertRaises(ConfigError):
            load_app_settings(cli_overrides={"MINI8_WORKERS": "0"})
        with self.assertRaises(ConfigError):
            load_app_settings(cli_overrides={"MINI8_LLM_CACHE_MODE": "invalid-mode"})
        with self.assertRaises(ConfigError):
            load_app_settings(cli_overrides={"DAILY_DEADLINE_AT": "25:99"})

    def test_in_memory_fakes_conform_to_port_protocols(self) -> None:
        run_store = InMemoryRunStore()
        artifact_store = InMemoryArtifactStore()
        gateway = FakeGatewayClient()
        sut = FakeSUTAdapter()

        self.assertIsInstance(run_store, RunStorePort)
        self.assertIsInstance(artifact_store, ArtifactStorePort)
        self.assertIsInstance(gateway, GatewayClient)
        self.assertIsInstance(sut, SUTAdapter)

        run_store.upsert_job("j1", {"status": "queued"})
        self.assertEqual(run_store.get_job("j1"), {"status": "queued"})
        self.assertEqual(len(run_store.list_jobs(status="queued")), 1)

        digest = artifact_store.write_artifact("k1", b"payload")
        self.assertEqual(len(digest), 64)
        self.assertEqual(artifact_store.read_artifact("k1"), b"payload")

        resp = gateway.post_json(
            "https://example.invalid/v1", headers={}, payload={"a": 1}, timeout=5.0
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(gateway.calls), 1)

        sut.add_messages(scope_id="s1", messages=[{"content": "hello memory"}])
        hits = sut.search(scope_id="s1", query="memory", top_k=5)
        self.assertEqual(len(hits), 1)


if __name__ == "__main__":
    unittest.main()
