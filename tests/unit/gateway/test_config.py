import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from template.gateway.config import (
    ConfigError,
    HotReloadWatcher,
    initialize_runtime,
    load_embedding_config,
    load_gateway_manifest,
    load_llm_config,
    parse_embedding_config,
    parse_llm_config,
)


def llm_config(revision: int = 1) -> dict:
    return {
        "schema_version": 1,
        "revision": revision,
        "api_keys": ["llm-a", "llm-b"],
        "max_upstream_concurrency": 20,
        "max_inflight_per_key": 10,
        "rpm_limit": 60,
        "rate_limit_cooldown_seconds": 60,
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
        self.assertEqual(parse_llm_config(llm_config()).max_inflight_per_key, 10)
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
                    embedding_concurrency=128,
                    embedding_max_inflight_per_key=128,
                    embedding_rpm_limit=2000,
                    embedding_tpm_limit=500000,
                    embedding_rate_limit_scope="per_token",
                    embedding_rate_limit_cooldown_seconds=30,
                    llm_model="test-model",
                )


class HotReloadTests(unittest.TestCase):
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
