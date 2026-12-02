"""Unit tests for exact-chat-v1 caching, rejection auditing, admission DB isolation, and RPM override."""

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

    def test_extract_uses_exact_chat_v1_and_hits_even_with_literal_uuid_in_text(self) -> None:
        """Modern mem2.0 extract prompts use exact-chat-v1 directly; even if user text
        contains a literal [ID: <uuid>] marker, responses cache and hit without rewriting.
        """
        literal_uuid = "11111111-1111-4111-8111-111111111111"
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
            "X-Mem2-Cache-Profile": "exact-chat-v1",
            "X-Mem2-Correlation-Id": "corr-1",
        }
        payload = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "Extract facts."},
                {"role": "user", "content": f"ID 1: I love hiking [ID: {literal_uuid}]."},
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

    def test_protocol_issue_skips_cache_write_and_records_audit_reason(self) -> None:
        """Non-JSON extract responses must not be cached and must log cache_write_rejected."""
        upstream = _CountingUpstream(
            lambda _n, _p: json.dumps(
                {
                    "id": "chatcmpl-bad",
                    "choices": [{"message": {"role": "assistant", "content": "plain non-json text"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
                }
            )
        )
        event_log = self.tmp_dir / "protocol-reject-events.jsonl"
        transport = response_transport.LocalTransport(
            upstream=upstream,
            event_log_path=event_log,
            llm_cache_mode="read-write",
        )
        headers = {
            "Authorization": "Bearer sk-test",
            "Content-Type": "application/json",
            "X-Mem2-Stage": "extract",
            "X-Mem2-Cache-Profile": "exact-chat-v1",
            "X-Mem2-Correlation-Id": "corr-bad",
        }
        payload = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "temperature": 0.0,
            "messages": [{"role": "user", "content": "ID 1: hello"}],
        }
        r1 = transport.post_json("http://127.0.0.1:9999/v1/chat/completions", headers=headers, payload=payload, timeout=30)
        self.assertEqual(r1.status_code, 200)
        rows = [json.loads(line) for line in event_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1].get("cache_write_rejected"), "protocol_issue:invalid_json")

        # Repeat call must still miss because the invalid response was not cached.
        r2 = transport.post_json("http://127.0.0.1:9999/v1/chat/completions", headers=headers, payload=payload, timeout=30)
        self.assertEqual(r2.header("X-Mem2-Cache-Status"), "miss")
        self.assertEqual(upstream.calls, 2)

    def test_unknown_profile_returns_400_in_both_read_write_and_bypass_modes(self) -> None:
        upstream = _CountingUpstream(lambda _n, _p: "{}")
        payload = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "messages": [{"role": "user", "content": "hi"}],
        }
        for mode in ("read-write", "bypass"):
            transport = response_transport.LocalTransport(
                upstream=upstream,
                event_log_path=self.tmp_dir / f"bad-profile-{mode}.jsonl",
                llm_cache_mode=mode,
            )
            for bad_profile in ("extract-v1", "dedup-batch-v1", " unknown "):
                headers = {
                    "Authorization": "Bearer sk-test",
                    "Content-Type": "application/json",
                    "X-Mem2-Stage": "extract",
                    "X-Mem2-Cache-Profile": bad_profile,
                    "X-Mem2-Correlation-Id": "corr-bad-profile",
                }
                resp = transport.post_json(
                    "http://127.0.0.1:9999/v1/chat/completions",
                    headers=headers,
                    payload=payload,
                    timeout=30,
                )
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()["error"]["code"], "unknown_cache_profile")
        self.assertEqual(upstream.calls, 0)

    def test_whitespace_profile_bypasses_and_malformed_200_never_crashes(self) -> None:
        bodies = iter(
            [
                "not-json",
                "[]",
                json.dumps({"choices": [{"message": None, "finish_reason": "stop"}], "usage": "bad"}),
                json.dumps({"choices": [{"message": {"content": "cut"}, "finish_reason": "length"}]}),
            ]
        )
        upstream = _CountingUpstream(lambda _n, _p: next(bodies))
        payload = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "messages": [{"role": "user", "content": "hi"}],
        }

        # Bypass mode with non-JSON 200 must NOT falsely record cache_write_rejected.
        bypass_log = self.tmp_dir / "bypass-malformed.jsonl"
        bypass_transport = response_transport.LocalTransport(
            upstream=upstream,
            event_log_path=bypass_log,
            llm_cache_mode="bypass",
        )
        r_bypass = bypass_transport.post_json(
            "http://127.0.0.1:9999/v1/chat/completions",
            headers={
                "Authorization": "Bearer sk-test",
                "Content-Type": "application/json",
                "X-Mem2-Stage": "answer",
                "X-Mem2-Cache-Profile": "   ",
            },
            payload=payload,
            timeout=30,
        )
        self.assertEqual(r_bypass.status_code, 200)
        bypass_rows = [json.loads(line) for line in bypass_log.read_text(encoding="utf-8").splitlines()]
        self.assertNotIn("cache_write_rejected", bypass_rows[-1])

        # read-write mode records exact validate_cache_response reasons without crashing.
        rw_log = self.tmp_dir / "rw-malformed.jsonl"
        rw_transport = response_transport.LocalTransport(
            upstream=upstream,
            event_log_path=rw_log,
            llm_cache_mode="read-write",
        )
        rw_headers = {
            "Authorization": "Bearer sk-test",
            "Content-Type": "application/json",
            "X-Mem2-Stage": "answer",
            "X-Mem2-Cache-Profile": " exact-chat-v1 ",
        }
        expected_reasons = [
            "response_body_not_object",
            "response_message_missing",
            "response_finish_reason_length",
        ]
        for expected_reason in expected_reasons:
            resp = rw_transport.post_json(
                "http://127.0.0.1:9999/v1/chat/completions",
                headers=rw_headers,
                payload=payload,
                timeout=30,
            )
            self.assertEqual(resp.status_code, 200)
            rows = [json.loads(line) for line in rw_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[-1].get("cache_write_rejected"), expected_reason)

    def test_enqueue_false_returns_200_and_logs_cache_write_dropped(self) -> None:
        content = json.dumps([{"content": "User likes tea", "source_id": "1"}])
        upstream = _CountingUpstream(
            lambda _n, _p: json.dumps(
                {
                    "id": "chatcmpl-drop",
                    "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            )
        )
        drop_log = self.tmp_dir / "drop-events.jsonl"
        transport = response_transport.LocalTransport(
            upstream=upstream,
            event_log_path=drop_log,
            llm_cache_mode="read-write",
        )
        fake_store = mock.MagicMock()
        fake_store.lookup.return_value = None
        fake_store.enqueue.return_value = False
        with mock.patch.object(response_transport, "llm_store", return_value=fake_store):
            resp = transport.post_json(
                "http://127.0.0.1:9999/v1/chat/completions",
                headers={
                    "Authorization": "Bearer sk-test",
                    "Content-Type": "application/json",
                    "X-Mem2-Stage": "extract",
                    "X-Mem2-Cache-Profile": "exact-chat-v1",
                },
                payload={
                    "model": "DeepSeek-V4.1-Flash-1017",
                    "messages": [{"role": "user", "content": "ID 1: tea"}],
                },
                timeout=30,
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["choices"][0]["message"]["content"], content)
        rows = [json.loads(line) for line in drop_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1].get("cache_write_rejected"), "cache_write_dropped")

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
