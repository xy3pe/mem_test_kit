from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from template.locomo.gateway_runtime import LocomoGatewaySettings
from template.locomo.gateway_runtime import LocomoGatewayRuntime


class LocomoGatewaySettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.llm_key = self.root / "llm.keys"
        self.embedding_key = self.root / "embedding.keys"
        self.llm_key.write_text(
            "llm-secret-1\nllm-secret-2\nllm-secret-3\nllm-secret-4\n",
            encoding="utf-8",
        )
        self.embedding_key.write_text("embedding-secret\n", encoding="utf-8")
        os.chmod(self.llm_key, 0o600)
        os.chmod(self.embedding_key, 0o600)

    def settings(self, **overrides: str) -> LocomoGatewaySettings:
        values = {
            "LOCOMO_LLM_MODEL": "glm-5.3",
            "LOCOMO_EMBED_MODEL": "bge-m3",
            "LOCOMO_LLM_UPSTREAM_URL": "http://provider.example/v1",
            "LOCOMO_EMBED_UPSTREAM_URL": "http://provider.example/v1",
            "LOCOMO_LLM_KEY_FILE": str(self.llm_key),
            "LOCOMO_EMBED_KEY_FILE": str(self.embedding_key),
            "LOCOMO_LLM_GATEWAY_PORT": "18959",
            "LOCOMO_EMBED_GATEWAY_PORT": "18960",
        }
        values.update(overrides)
        return LocomoGatewaySettings.from_environment(values)

    def _external_manifest(self) -> Path:
        external = self.root / "shared/gateway-manifest.json"
        external.parent.mkdir(exist_ok=True)
        external.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "providers": {
                        "llm": {
                            "config_file": "/app/gateway-runtime/llm-gateway.json",
                            "url": "http://127.0.0.1:8000",
                            "pid_file": "/app/gateway-runtime/llm.pid",
                            "log_file": "/app/gateway-runtime/llm.log",
                            "local_tokens": ["mem2-extract", "mem2-qa"],
                        },
                        "embedding": {
                            "config_file": "/app/gateway-runtime/embedding-gateway.json",
                            "url": "http://127.0.0.1:8000",
                            "pid_file": "/app/gateway-runtime/embedding.pid",
                            "log_file": "/app/gateway-runtime/embedding.log",
                            "local_tokens": ["mem2-local"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        external.chmod(0o600)
        return external

    def test_external_mode_starts_only_embedding_gateway(self) -> None:
        settings = self.settings(
            LOCOMO_LLM_GATEWAY_URL="http://127.0.0.1:18959",
            LOCOMO_LLM_GATEWAY_MANIFEST=str(self._external_manifest()),
        )
        runtime = LocomoGatewayRuntime(
            settings=settings,
            runtime_dir=self.root / "runtime-start",
        )
        process = mock.Mock()
        process.poll.return_value = None
        with (
            mock.patch(
                "template.locomo.gateway_runtime.subprocess.Popen",
                return_value=process,
            ) as popen,
            mock.patch.object(runtime, "_wait_ready"),
        ):
            runtime.start()

        command = popen.call_args.args[0]
        self.assertIn("gateway.embedding_gateway", command)
        self.assertNotIn("gateway.llm_gateway", command)
        self.assertEqual(set(runtime._processes), {"embedding"})

    def test_prepare_uses_locomo_cache_and_private_files(self) -> None:
        settings = self.settings()
        runtime_dir = self.root / "runtime"
        manifest = settings.prepare(runtime_dir)

        self.assertEqual(
            settings.llm_endpoint,
            "http://provider.example/v1/chat/completions",
        )
        self.assertEqual(
            settings.embedding_endpoint,
            "http://provider.example/v1/embeddings",
        )
        self.assertEqual(stat.S_IMODE(runtime_dir.stat().st_mode), 0o700)
        for name in (
            "llm-gateway.json",
            "embedding-gateway.json",
            "gateway-manifest.json",
        ):
            path = runtime_dir / name
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        llm_config = json.loads((runtime_dir / "llm-gateway.json").read_text())
        self.assertEqual(
            llm_config["cache_path"],
            "/home/agent-memory/cache/memory_eval/locomo/llm-response-v1/cache.sqlite3",
        )
        self.assertNotIn("longmemeval", llm_config["cache_path"])
        self.assertEqual(llm_config["cache_mode"], "read-write-required")
        self.assertEqual(llm_config["schema_version"], 3)
        self.assertEqual(
            llm_config["upstreams"][0]["url"],
            "http://provider.example/v1/chat/completions",
        )
        self.assertEqual(
            llm_config["upstreams"][0]["canonical_model_id"],
            "glm-5.3",
        )
        self.assertEqual(llm_config["max_upstream_concurrency"], 20)
        self.assertEqual(llm_config["model_routes"], {"glm-5.3": "glm-5.3"})
        self.assertEqual(llm_config["credentials"][0]["max_inflight"], 10)
        self.assertEqual(settings.llm_concurrency, 20)
        embedding_config = json.loads(
            (runtime_dir / "embedding-gateway.json").read_text()
        )
        self.assertEqual(settings.embedding_max_inflight_per_key, 64)
        self.assertEqual(embedding_config["max_inflight_per_key"], 64)
        self.assertEqual(embedding_config["max_upstream_concurrency"], 128)
        self.assertEqual(
            manifest["providers"]["llm"]["url"],
            "http://127.0.0.1:18959",
        )
        self.assertEqual(
            manifest["providers"]["embedding"]["url"],
            "http://127.0.0.1:18960",
        )

    def test_rejects_group_or_world_readable_key_file(self) -> None:
        os.chmod(self.llm_key, 0o640)
        with self.assertRaisesRegex(ValueError, "must not be group/world accessible"):
            self.settings()

    def test_rejects_longmemeval_cache_path(self) -> None:
        with self.assertRaisesRegex(ValueError, "must not point at a LongMemEval"):
            self.settings(LOCOMO_CACHE_PATH="/tmp/longmemeval/cache.sqlite3")

    def test_llm_key_file_requires_four_unique_keys(self) -> None:
        self.llm_key.write_text("one\ntwo\nthree\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "at least 4 keys"):
            self.settings()

        self.llm_key.write_text("one\ntwo\nthree\nthree\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate keys"):
            self.settings()

    def test_external_llm_gateway_does_not_create_local_llm_runtime(self) -> None:
        external = self.root / "shared/gateway-manifest.json"
        external.parent.mkdir()
        external.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "providers": {
                        "llm": {
                            "config_file": "/app/gateway-runtime/llm-gateway.json",
                            "url": "http://127.0.0.1:8000",
                            "pid_file": "/app/gateway-runtime/llm.pid",
                            "log_file": "/app/gateway-runtime/llm.log",
                            "local_tokens": ["mem2-extract", "mem2-qa"],
                        },
                        "embedding": {
                            "config_file": "/app/gateway-runtime/embedding-gateway.json",
                            "url": "http://127.0.0.1:8000",
                            "pid_file": "/app/gateway-runtime/embedding.pid",
                            "log_file": "/app/gateway-runtime/embedding.log",
                            "local_tokens": ["mem2-local"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        external.chmod(0o600)
        settings = self.settings(
            LOCOMO_LLM_GATEWAY_URL="http://127.0.0.1:18959",
            LOCOMO_LLM_GATEWAY_MANIFEST=str(external),
        )
        runtime_dir = self.root / "runtime-external"
        manifest = settings.prepare(runtime_dir)

        self.assertFalse((runtime_dir / "llm-gateway.json").exists())
        self.assertTrue((runtime_dir / "embedding-gateway.json").is_file())
        self.assertEqual(
            manifest["providers"]["llm"]["local_tokens"],
            ["mem2-extract", "mem2-qa"],
        )

    def test_provider_root_gets_versioned_openai_paths(self) -> None:
        settings = self.settings(
            LOCOMO_LLM_UPSTREAM_URL="http://provider.example",
            LOCOMO_EMBED_UPSTREAM_URL="http://provider.example",
        )
        self.assertEqual(
            settings.llm_endpoint,
            "http://provider.example/v1/chat/completions",
        )
        self.assertEqual(
            settings.embedding_endpoint,
            "http://provider.example/v1/embeddings",
        )

    def test_rejects_ambiguous_locomo_key_variable_typo(self) -> None:
        with self.assertRaisesRegex(ValueError, "LOCOMO_EMBED_KEY_FILE"):
            self.settings(LOCOMO_EMBED_KEY_FILE="")


if __name__ == "__main__":
    unittest.main()
