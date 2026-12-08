import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from template.gateway.config import (
    ConfigError,
    HotReloadWatcher,
    canonical_model_id_has_version_anchor,
    initialize_runtime,
    load_embedding_config,
    load_gateway_manifest,
    load_llm_config,
    parse_embedding_config,
    parse_llm_config,
)


def llm_config(revision: int = 1) -> dict:
    return {
        "schema_version": 3,
        "revision": revision,
        "model_routes": {"test-model": "test-model-v1"},
        "upstreams": [
            {
                "id": "primary",
                "url": "http://127.0.0.1:9000/v1/chat/completions",
                "model": "test-model",
                "canonical_model_id": "test-model-v1",
                "request_timeout_seconds": 60,
            }
        ],
        "credentials": [
            {
                "id": "key-a",
                "api_key": "llm-a",
                "upstream_id": "primary",
                "max_inflight": 10,
            },
            {
                "id": "key-b",
                "api_key": "llm-b",
                "upstream_id": "primary",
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
        "cache_mode": "read-write",
        "cache_path": "/tmp/mem2-phase4-cache.sqlite3",
        "cache_reader_connections": 2,
        "cache_writer_queue_size": 2048,
        "cache_zlib_level": 3,
        "cache_busy_timeout_ms": 5000,
        "cache_write_wait_seconds": 5,
    }


def embedding_config(revision: int = 1) -> dict:
    return {
        "schema_version": 1,
        "revision": revision,
        "api_keys": ["embed-a"],
        "max_upstream_concurrency": 128,
        "max_inflight_per_key": 128,
        "rpm_limit": 2000,
        "tpm_limit": 500000,
        "rate_limit_scope": "per_token",
        "rate_limit_cooldown_seconds": 30,
    }


class ConfigSchemaTests(unittest.TestCase):
    def test_provider_schemas_are_strict_and_independent(self) -> None:
        parsed = parse_llm_config(llm_config())
        self.assertEqual(parsed.model_routes, {"test-model": "test-model-v1"})
        self.assertEqual(parsed.credentials[0].max_inflight, 10)
        self.assertEqual(parsed.credentials[0].upstream.model, "test-model")
        self.assertEqual(parsed.credentials[0].upstream.canonical_model_id, "test-model-v1")
        self.assertEqual(parsed.credentials[0].upstream.request_timeout_seconds, 60)
        self.assertEqual(parse_llm_config(llm_config()).cache_mode, "read-write")
        self.assertEqual(parse_embedding_config(embedding_config()).tpm_limit, 500000)
        invalid = embedding_config()
        invalid["quota_reset_time"] = "00:00"
        with self.assertRaises(ConfigError):
            parse_embedding_config(invalid)
        with self.assertRaises(ConfigError):
            parse_llm_config({**llm_config(), "revision": 0})
        for field, value in (
            ("cache_mode", "disabled"),
            ("cache_reader_connections", 0),
            ("cache_reader_connections", 33),
            ("cache_zlib_level", 10),
            ("cache_write_wait_seconds", -1),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(ConfigError):
                    parse_llm_config({**llm_config(), field: value})

    def test_multiple_provider_models_sharing_canonical_id_require_explicit_equivalence(
        self,
    ) -> None:
        raw = llm_config()
        raw["upstreams"].append(
            {
                "id": "secondary",
                "url": "http://127.0.0.1:9001/v1/chat/completions",
                "model": "vendor/test-model",
                "canonical_model_id": "test-model-v1",
                "request_timeout_seconds": 60,
            }
        )
        raw["credentials"].append(
            {
                "id": "key-c",
                "api_key": "llm-c",
                "upstream_id": "secondary",
                "max_inflight": 10,
            }
        )
        with self.assertRaisesRegex(ConfigError, "equivalent_provider_models"):
            parse_llm_config(raw)

        raw["equivalent_provider_models"] = {
            "test-model-v1": ["test-model", "vendor/test-model"]
        }
        parsed = parse_llm_config(raw)
        self.assertEqual(
            parsed.equivalent_provider_models["test-model-v1"],
            ("test-model", "vendor/test-model"),
        )

        # Whitespace in canonical_model_id is rejected fail-closed.
        bad_ws = llm_config()
        bad_ws["upstreams"][0]["canonical_model_id"] = "test model v1"
        bad_ws["model_routes"] = {"test-model": "test model v1"}
        with self.assertRaisesRegex(ConfigError, "whitespace"):
            parse_llm_config(bad_ws)

        self.assertTrue(canonical_model_id_has_version_anchor("DeepSeek-V4.1-Flash-1017"))
        self.assertTrue(canonical_model_id_has_version_anchor("test-model-v1"))
        self.assertTrue(canonical_model_id_has_version_anchor("glm-5.2"))
        self.assertFalse(canonical_model_id_has_version_anchor("deepseek"))
        self.assertFalse(canonical_model_id_has_version_anchor("default-model"))

    def test_initialization_writes_independent_files_and_refuses_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            llm_keys = root / "llm.keys"
            embedding_keys = root / "embedding.keys"
            llm_keys.write_text("llm-a\nllm-b\n")
            embedding_keys.write_text("embed-a\n")
            manifest = initialize_runtime(
                runtime_dir=root / "runtime",
                llm_key_file=llm_keys,
                embedding_key_file=embedding_keys,
                llm_port=4100,
                embedding_port=4101,
                llm_concurrency=20,
                llm_max_inflight_per_key=10,
                llm_rpm_limit=60,
                llm_rate_limit_cooldown_seconds=60,
                llm_quota_reset_time="00:00",
                llm_quota_reset_timezone="Asia/Shanghai",
                llm_quota_fallback_probe_interval_seconds=3600,
                llm_upstream_url="http://127.0.0.1:9000/v1/chat/completions",
                llm_canonical_model_id="test-model-v1",
                llm_request_timeout_seconds=60,
                embedding_concurrency=128,
                embedding_max_inflight_per_key=128,
                embedding_rpm_limit=2000,
                embedding_tpm_limit=500000,
                embedding_rate_limit_scope="per_token",
                embedding_rate_limit_cooldown_seconds=30,
                llm_model="test-model",
            )
            self.assertEqual(set(manifest["providers"]), {"llm", "embedding"})
            providers = load_gateway_manifest(root / "runtime/gateway-manifest.json")
            self.assertEqual(load_llm_config(providers["llm"].config_file).rpm_limit, 60)
            self.assertEqual(
                load_llm_config(providers["llm"].config_file).credentials[0].upstream.url,
                "http://127.0.0.1:9000/v1/chat/completions",
            )
            llm = load_llm_config(providers["llm"].config_file)
            self.assertEqual(llm.cache_mode, "read-write")
            self.assertEqual(llm.cache_reader_connections, 2)
            self.assertEqual(
                load_embedding_config(providers["embedding"].config_file).rpm_limit,
                2000,
            )
            with self.assertRaises(ConfigError):
                initialize_runtime(
                    runtime_dir=root / "runtime",
                    llm_key_file=llm_keys,
                    embedding_key_file=embedding_keys,
                    llm_port=4100,
                    embedding_port=4101,
                    llm_concurrency=20,
                    llm_max_inflight_per_key=10,
                    llm_rpm_limit=60,
                    llm_rate_limit_cooldown_seconds=60,
                    llm_quota_reset_time="00:00",
                    llm_quota_reset_timezone="Asia/Shanghai",
                    llm_quota_fallback_probe_interval_seconds=3600,
                    llm_upstream_url="http://127.0.0.1:9000/v1/chat/completions",
                    llm_canonical_model_id="test-model-v1",
                    llm_request_timeout_seconds=60,
                    embedding_concurrency=128,
                    embedding_max_inflight_per_key=128,
                    embedding_rpm_limit=2000,
                    embedding_tpm_limit=500000,
                    embedding_rate_limit_scope="per_token",
                    embedding_rate_limit_cooldown_seconds=30,
                    llm_model="test-model",
                )


class HotReloadTests(unittest.TestCase):
    def test_manifest_accepts_independent_rerank_provider(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "gateway-manifest.json"
            providers = {
                name: {
                    "config_file": f"/tmp/{name}.json",
                    "url": "http://127.0.0.1:8000",
                    "pid_file": f"/tmp/{name}.pid",
                    "log_file": f"/tmp/{name}.log",
                    "local_tokens": [f"{name}-token"],
                }
                for name in ("llm", "embedding", "rerank")
            }
            path.write_text(
                json.dumps({"schema_version": 1, "providers": providers}),
                encoding="utf-8",
            )
            self.assertEqual(set(load_gateway_manifest(path)), {"llm", "embedding", "rerank"})

    def test_revision_increases_and_invalid_revision_keeps_previous(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "llm.json"
            path.write_text(json.dumps(llm_config(1)))
            applied = []
            watcher = HotReloadWatcher(
                path,
                load_llm_config,
                applied.append,
                threading.Event(),
                interval_seconds=0.01,
            )
            self.assertTrue(watcher.poll_once())
            self.assertEqual(applied[-1].revision, 1)
            path.write_text(json.dumps(llm_config(1)))
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            self.assertFalse(watcher.poll_once())
            self.assertEqual(watcher.reload_failures, 1)
            path.write_text(json.dumps(llm_config(2)))
            self.assertTrue(watcher.poll_once())
            self.assertEqual(applied[-1].revision, 2)


if __name__ == "__main__":
    unittest.main()
    def test_model_aliases_map_to_one_canonical_model(self) -> None:
        raw = llm_config()
        raw["upstreams"].append(
            {
                "id": "secondary",
                "url": "http://127.0.0.1:9001/v1/chat/completions",
                "model": "vendor/test-model",
                "canonical_model_id": "test-model-v1",
                "request_timeout_seconds": 900,
            }
        )
        raw["credentials"].append(
            {
                "id": "key-c",
                "api_key": "llm-c",
                "upstream_id": "secondary",
                "max_inflight": 10,
            }
        )
        parsed = parse_llm_config(raw)
        self.assertEqual(
            {item.canonical_model_id for item in parsed.upstreams},
            {"test-model-v1"},
        )

    def test_shared_secret_may_bind_to_distinct_upstreams(self) -> None:
        raw = llm_config()
        raw["upstreams"].append(
            {
                "id": "secondary",
                "url": "http://127.0.0.1:9001/v1/chat/completions",
                "model": "other-model",
                "canonical_model_id": "other-model",
                "request_timeout_seconds": 60,
            }
        )
        raw["model_routes"]["other-model"] = "other-model"
        raw["credentials"].append(
            {
                "id": "key-c",
                "api_key": "llm-a",
                "upstream_id": "secondary",
                "max_inflight": 10,
            }
        )
        parsed = parse_llm_config(raw)
        self.assertEqual(len(parsed.credentials), 3)

    def test_invalid_credential_and_model_routes_are_rejected(self) -> None:
        conflict = llm_config()
        conflict["upstreams"].append(
            {
                "id": "conflict",
                "url": "http://127.0.0.1:9001/v1/chat/completions",
                "model": "test-model",
                "canonical_model_id": "other-model",
                "request_timeout_seconds": 60,
            }
        )
        conflict["credentials"].append(
            {
                "id": "key-c",
                "api_key": "llm-c",
                "upstream_id": "conflict",
                "max_inflight": 10,
            }
        )
        with self.assertRaises(ConfigError):
            parse_llm_config(conflict)

        duplicate_id = llm_config()
        duplicate_id["credentials"][1]["id"] = "key-a"
        with self.assertRaises(ConfigError):
            parse_llm_config(duplicate_id)

        duplicate_secret = llm_config()
        duplicate_secret["credentials"][1]["api_key"] = "llm-a"
        with self.assertRaises(ConfigError):
            parse_llm_config(duplicate_secret)

        missing_upstream = llm_config()
        missing_upstream["credentials"][0]["upstream_id"] = "missing"
        with self.assertRaises(ConfigError):
            parse_llm_config(missing_upstream)

        missing_route = llm_config()
        missing_route["model_routes"] = {"test-model": "unknown-model"}
        with self.assertRaises(ConfigError):
            parse_llm_config(missing_route)
