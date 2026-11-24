import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from template.gateway.config import load_llm_config
from template.gateway.llm_gateway import LLMGatewayRuntime, create_server
from tests.integration.gateway.support import FakeUpstream


ROOT = Path(__file__).resolve().parents[3]


def llm_config(revision: int) -> dict:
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
        "cache_path": "/tmp/mem2-evalctl-cache.sqlite3",
        "cache_reader_connections": 2,
        "cache_writer_queue_size": 2048,
        "cache_zlib_level": 3,
        "cache_busy_timeout_ms": 5000,
        "cache_write_wait_seconds": 5,
    }


class EvalctlGatewayTests(unittest.TestCase):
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
            local_tokens=["mem2-extract", "mem2-qa"],
            config_path=self.config_path,
            state_file=self.root / "runtime/llm-state.json",
            audit_jsonl=self.root / "runtime/llm-audit.jsonl",
            loader=load_llm_config,
            default_timeout_seconds=5,
            watcher_interval_seconds=0.02,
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
                            "local_tokens": ["mem2-extract", "mem2-qa"],
                        },
                        "embedding": {
                            "config_file": str(self.root / "runtime/embedding.json"),
                            "url": "http://127.0.0.1:1",
                            "pid_file": str(self.root / "runtime/embedding.pid"),
                            "log_file": str(self.root / "runtime/embedding.log"),
                            "local_tokens": ["mem2-local"],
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

    def evalctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PYTHONPATH": f"{ROOT / 'template'}:{ROOT}",
        }
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "evaluation.scripts.evalctl",
                "gateway",
                *args,
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_config_publish_waits_for_revision_and_drain_is_visible(self) -> None:
        candidate = self.root / "candidate.json"
        candidate.write_text(json.dumps(llm_config(2)), encoding="utf-8")
        published = self.evalctl(
            "config",
            "llm",
            "--manifest",
            str(self.manifest),
            "--file",
            str(candidate),
            "--wait-seconds",
            "3",
        )
        self.assertEqual(published.returncode, 0, published.stderr)
        self.assertEqual(json.loads(published.stdout)["revision"], 2)
        self.assertEqual(self.runtime.health()["revision"], 2)

        status = self.evalctl(
            "status",
            "--manifest",
            str(self.manifest),
            "--provider",
            "llm",
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["llm"]["health"]["revision"], 2)

        drained = self.evalctl(
            "drain",
            "llm",
            "--manifest",
            str(self.manifest),
            "--timeout-seconds",
            "1",
        )
        self.assertEqual(drained.returncode, 0, drained.stderr)
        self.assertTrue(json.loads(drained.stdout)["llm"]["ok"])
        self.assertTrue(self.runtime.health()["draining"])

    def test_non_increasing_revision_is_rejected_without_publish(self) -> None:
        before = self.config_path.read_bytes()
        candidate = self.root / "candidate.json"
        candidate.write_text(json.dumps(llm_config(1)), encoding="utf-8")
        result = self.evalctl(
            "config",
            "llm",
            "--manifest",
            str(self.manifest),
            "--file",
            str(candidate),
            "--wait-seconds",
            "1",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("revision must increase", result.stderr)
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_scale_hot_updates_global_concurrency_and_revision(self) -> None:
        scaled = self.evalctl(
            "scale",
            "llm",
            "--manifest",
            str(self.manifest),
            "--max-upstream-concurrency",
            "7",
            "--wait-seconds",
            "3",
        )
        self.assertEqual(scaled.returncode, 0, scaled.stderr)
        payload = json.loads(scaled.stdout)
        self.assertEqual(payload["revision"], 2)
        self.assertEqual(payload["max_upstream_concurrency"], 7)
        self.assertEqual(self.runtime.health()["revision"], 2)
        self.assertEqual(self.runtime.snapshot()["concurrency"]["limit"], 7)

    def test_scale_rejects_non_positive_concurrency(self) -> None:
        before = self.config_path.read_bytes()
        result = self.evalctl(
            "scale",
            "llm",
            "--manifest",
            str(self.manifest),
            "--max-upstream-concurrency",
            "0",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("must be positive", result.stderr)
        self.assertEqual(self.config_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
