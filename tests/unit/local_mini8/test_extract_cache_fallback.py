"""Unit tests for extract-v1 deterministic-ID cache fallback, admission DB isolation, and RPM override."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
TEMPLATE_DIR = REPO_ROOT / "template"
for _p in (str(TEMPLATE_DIR), str(MINI8_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.model_access.common_call import HttpResponse  # noqa: E402
import response_transport  # noqa: E402
import suite_config  # noqa: E402


class _CountingUpstream:
    def __init__(self, body_factory):
        self.body_factory = body_factory
        self.calls = 0

    def post_json(self, url, *, headers, payload, timeout):
        self.calls += 1
        body = self.body_factory(self.calls, payload)
        return HttpResponse(200, {"Content-Type": "application/json"}, body.encode("utf-8"))


class ExtractCacheFallbackAndAdmissionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.cache_dir = self.tmp_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "MINI8_CACHE_DIR": str(self.cache_dir),
                "API_BASE": "http://127.0.0.1:9999/v1",
                "API_KEY": "sk-test-single-key-1234567890",
                "MINI8_LLM_RPM": "6000",
                "MINI8_LLM_CACHE_MODE": "read-write",
                "MINI8_ALLOW_THINKING": "false",
            },
            clear=False,
        )
        self._env_patch.start()
        # Clear any cached ResponseCacheStore handles from prior tests.
        with response_transport._LOCK:
            for store in list(response_transport._STORES.values()):
                store.close()
            response_transport._STORES.clear()

    def tearDown(self) -> None:
        with response_transport._LOCK:
            for store in list(response_transport._STORES.values()):
                store.close()
            response_transport._STORES.clear()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_extract_without_uuid_falls_back_to_exact_chat_and_hits_on_repeat(self) -> None:
        """Modern mem2.0 extract prompts use deterministic short IDs (no UUID).
        Non-empty responses must be stored and hit on repeat calls instead of
        being silently dropped by CacheResponseInvalid(response_source_id_unknown).
        """
        content = json.dumps(
            [{"content": "User likes hiking", "source_id": "1", "type": "preference"}]
        )
        upstream = _CountingUpstream(
            lambda _n, _p: json.dumps(
                {
                    "id": "chatcmpl-1",
                    "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
                }
            )
        )
        event_log = self.tmp_dir / "cache-events.jsonl"
        transport = response_transport.LocalTransport(
            upstream=upstream,
            event_log_path=event_log,
            llm_cache_mode="read-write",
        )
        headers = {
            "Authorization": "Bearer sk-test",
            "Content-Type": "application/json",
            "X-Mem2-Stage": "extract",
            "X-Mem2-Cache-Profile": "extract-v1",
            "X-Mem2-Correlation-Id": "corr-1",
        }
        payload = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "Extract facts."},
                {"role": "user", "content": "ID 1: I love hiking in the Alps."},
            ],
        }
        r1 = transport.post_json("http://127.0.0.1:9999/v1/chat/completions", headers=headers, payload=payload, timeout=30)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.header("X-Mem2-Cache-Status"), "miss")
        self.assertEqual(upstream.calls, 1)

        # Flush async writer queue cleanly (simulate process restart).
        with response_transport._LOCK:
            for store in list(response_transport._STORES.values()):
                store.close()
            response_transport._STORES.clear()

        r2 = transport.post_json("http://127.0.0.1:9999/v1/chat/completions", headers=headers, payload=payload, timeout=30)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.header("X-Mem2-Cache-Status"), "hit")
        self.assertEqual(upstream.calls, 1, "Second identical extract call must hit SQLite cache")
        self.assertEqual(r2.json()["choices"][0]["message"]["content"], content)

    def test_extract_with_uuid_keeps_placeholder_normalization(self) -> None:
        """Legacy UUID-marked extract prompts must still use extract-v1 placeholder restoration."""
        uuid1 = "11111111-1111-4111-8111-111111111111"
        uuid2 = "22222222-2222-4222-8222-222222222222"

        def _body(_n, _p):
            content = json.dumps(
                [{"content": "User likes tea", "source_id": uuid1, "type": "preference"}]
            )
            return json.dumps(
                {
                    "id": "chatcmpl-u1",
                    "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
                }
            )

        upstream = _CountingUpstream(_body)
        transport = response_transport.LocalTransport(
            upstream=upstream,
            event_log_path=self.tmp_dir / "uuid-events.jsonl",
            llm_cache_mode="read-write",
        )
        headers = {
            "Authorization": "Bearer sk-test",
            "Content-Type": "application/json",
            "X-Mem2-Stage": "extract",
            "X-Mem2-Cache-Profile": "extract-v1",
            "X-Mem2-Correlation-Id": "corr-u1",
        }
        payload1 = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "Extract facts."},
                {"role": "user", "content": f"[ID: {uuid1}]\nI drink green tea."},
            ],
        }
        payload2 = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "Extract facts."},
                {"role": "user", "content": f"[ID: {uuid2}]\nI drink green tea."},
            ],
        }
        r1 = transport.post_json("http://127.0.0.1:9999/v1/chat/completions", headers=headers, payload=payload1, timeout=30)
        self.assertEqual(r1.header("X-Mem2-Cache-Status"), "miss")
        with response_transport._LOCK:
            for store in list(response_transport._STORES.values()):
                store.close()
            response_transport._STORES.clear()

        r2 = transport.post_json("http://127.0.0.1:9999/v1/chat/completions", headers=headers, payload=payload2, timeout=30)
        self.assertEqual(r2.header("X-Mem2-Cache-Status"), "hit")
        self.assertEqual(upstream.calls, 1)
        restored = json.loads(r2.json()["choices"][0]["message"]["content"])
        self.assertEqual(restored[0]["source_id"], uuid2)

    def test_provider_admission_uses_separate_sqlite_file(self) -> None:
        """provider_admission writes must go to provider-admission.sqlite3, not llm-responses.sqlite3."""
        response_transport.acquire_llm_key_slot(deadline=None)
        adm_db = self.cache_dir / "provider-admission.sqlite3"
        llm_db = self.cache_dir / "llm-responses.sqlite3"
        self.assertTrue(adm_db.is_file(), "Expected separate provider-admission.sqlite3")
        conn = sqlite3.connect(str(adm_db))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        self.assertIn("provider_admission", tables)
        if llm_db.exists():
            conn2 = sqlite3.connect(str(llm_db))
            tables2 = {r[0] for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            conn2.close()
            self.assertNotIn("provider_admission", tables2)

    def test_daily_suite_rpm_and_workers_env_override(self) -> None:
        cfg = suite_config.load_suite_config(
            MINI8_DIR / "daily_suite.yml",
            env={"MINI8_WORKERS": "32", "MINI8_LLM_RPM": "60"},
        )
        self.assertTrue(cfg.targets)
        for t in cfg.targets:
            self.assertEqual(t.workers, 32)
            self.assertEqual(t.llm.rpm, 60.0)


if __name__ == "__main__":
    unittest.main()
