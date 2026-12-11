"""Unit tests for protocol-issue cache rejection, refresh fallback, and namespace isolation."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from mem_eval.model_access.common_call import CallPolicy, HttpResponse, ModelCallContext
from mem_eval.model_access.llm_call import LLMCall, LLMCallConfig
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import LLMStage
from mem_eval_workbench.daily import response_transport as rt


class _CountingUpstream:
    def __init__(self, handler: Callable[[int, dict[str, Any]], str]) -> None:
        self.calls = 0
        self._handler = handler

    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        _ = url, headers, timeout
        self.calls += 1
        body = self._handler(self.calls, payload).encode("utf-8")
        return HttpResponse(200, {"Content-Type": "application/json"}, body)


def _chat_body(content: str, *, msg_id: str = "chatcmpl-1", reasoning: str = "") -> str:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return json.dumps(
        {
            "id": msg_id,
            "choices": [{"message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )


class ExtractCacheFallbackTests(unittest.TestCase):
    """Verify protocol rejection, refresh overwrite, namespace sharing, and vector self-heal."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.cache_dir = self.tmp_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.events_log = self.tmp_dir / "cache-events.jsonl"
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "API_BASE": "http://127.0.0.1:9999/v1",
                "MINI8_CACHE_DIR": str(self.cache_dir),
                "MINI8_LLM_RPM": "60000",
                "MINI8_ALLOW_THINKING": "false",
            },
            clear=False,
        )
        self._env_patch.start()
        rt.close_llm_stores()
        rt.close_vector_readers()

    def tearDown(self) -> None:
        rt.close_llm_stores()
        rt.close_vector_readers()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_extract_cache_hit_protocol_issue_retries_with_refresh_and_heals_cache(self) -> None:
        bad_content = "sorry, cannot extract"
        good_content = json.dumps([{"content": "User likes tea", "source_id": "1"}])
        upstream = _CountingUpstream(
            lambda n, _p: _chat_body(bad_content if n == 1 else good_content, msg_id=f"c-{n}")
        )
        transport = rt.LocalTransport(
            upstream=upstream,
            event_log_path=self.events_log,
            llm_cache_mode="read-write",
        )
        cfg = LLMCallConfig(
            endpoint="http://127.0.0.1:9999/v1/chat/completions",
            api_key="sk-test",
            stage=LLMStage.EXTRACT,
            policy=CallPolicy(max_attempts=2, attempt_timeout_seconds=30, deadline_seconds=60),
            cache_profile="exact-chat-v1",
            retry_protocol_issue=True,
        )
        caller = LLMCall(cfg, transport=transport)
        req = LLMRequest(
            model="DeepSeek-V4.1-Flash-1017",
            messages=({"role": "user", "content": "ID 1: I like tea."},),
            max_tokens=512,
        )
        ctx = ModelCallContext(
            run_id="r1",
            sample_id="q1",
            query_id="q1",
            correlation_id="corr-1",
        )
        result = caller.execute(req, ctx)
        self.assertEqual(result.content, good_content)
        self.assertEqual(upstream.calls, 2)

        # Follow-up call hits healed cache with zero extra upstream calls.
        result2 = caller.execute(req, ctx)
        self.assertEqual(result2.content, good_content)
        self.assertEqual(upstream.calls, 2)

        rows = [json.loads(line) for line in self.events_log.read_text("utf-8").splitlines()]
        self.assertTrue(str(rows[0].get("cache_write_rejected", "")).startswith("protocol_issue:"))
        self.assertEqual(rows[-1].get("cache_status"), "hit")

    def test_protocol_issue_and_enqueue_false_log_rejection_reasons(self) -> None:
        content = json.dumps([{"content": "User likes tea", "source_id": "1"}])
        upstream = _CountingUpstream(lambda _n, _p: _chat_body(content, msg_id="drop-1"))
        drop_log = self.tmp_dir / "drop-events.jsonl"
        transport = rt.LocalTransport(
            upstream=upstream,
            event_log_path=drop_log,
            llm_cache_mode="read-write",
        )
        fake_store = mock.MagicMock()
        fake_store.lookup.return_value = None
        fake_store.put_sync.return_value = False
        with mock.patch.object(rt, "llm_store", return_value=fake_store):
            resp = transport.post_json(
                "http://127.0.0.1:9999/v1/chat/completions",
                headers={
                    "Authorization": "Bearer sk-test",
                    "Content-Type": "application/json",
                    "X-MemEval-Stage": "extract",
                    "X-MemEval-Cache-Profile": "exact-chat-v1",
                },
                payload={
                    "model": "DeepSeek-V4.1-Flash-1017",
                    "messages": [{"role": "user", "content": "ID 1: tea"}],
                },
                timeout=30.0,
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["choices"][0]["message"]["content"], content)
        rows = [json.loads(line) for line in drop_log.read_text("utf-8").splitlines()]
        self.assertEqual(rows[-1].get("cache_write_rejected"), "cache_write_dropped")

    def test_provider_admission_uses_separate_sqlite_file(self) -> None:
        rt.acquire_llm_key_slot(deadline=None)
        adm_db = self.cache_dir / "provider-admission.sqlite3"
        llm_db = self.cache_dir / "llm-responses.sqlite3"
        self.assertTrue(adm_db.is_file())
        conn = sqlite3.connect(str(adm_db))
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
        self.assertIn("provider_admission", tables)
        if llm_db.exists():
            conn2 = sqlite3.connect(str(llm_db))
            try:
                tables2 = {
                    r[0] for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            finally:
                conn2.close()
            self.assertNotIn("provider_admission", tables2)

    def test_cached_response_with_reasoning_rejected_when_thinking_disabled(self) -> None:
        payload = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "temperature": 0.0,
            "messages": [{"role": "user", "content": "reasoning check"}],
        }
        headers = {
            "Authorization": "Bearer sk-test",
            "Content-Type": "application/json",
            "X-MemEval-Stage": "answer",
            "X-MemEval-Cache-Profile": "exact-chat-v1",
        }
        with mock.patch.dict(os.environ, {"MINI8_ALLOW_THINKING": "true"}, clear=False):
            upstream_seed = _CountingUpstream(
                lambda _n, _p: _chat_body("42", msg_id="think-1", reasoning="step by step")
            )
            t_seed = rt.LocalTransport(
                upstream=upstream_seed,
                event_log_path=self.tmp_dir / "seed-think.jsonl",
                llm_cache_mode="read-write",
            )
            r_seed = t_seed.post_json(
                "http://127.0.0.1:9999/v1/chat/completions",
                headers=headers,
                payload=payload,
                timeout=30.0,
            )
            self.assertEqual(r_seed.status_code, 200)

        upstream_no_think = _CountingUpstream(lambda _n, _p: "{}")
        no_think_log = self.tmp_dir / "no-think.jsonl"
        t_no_think = rt.LocalTransport(
            upstream=upstream_no_think,
            event_log_path=no_think_log,
            llm_cache_mode="read-write",
        )
        r_reject = t_no_think.post_json(
            "http://127.0.0.1:9999/v1/chat/completions",
            headers=headers,
            payload=payload,
            timeout=30.0,
        )
        self.assertEqual(r_reject.status_code, 422)
        self.assertEqual(r_reject.json()["error"]["code"], "thinking_mode_active")
        self.assertEqual(upstream_no_think.calls, 0)
        rows = [json.loads(line) for line in no_think_log.read_text("utf-8").splitlines()]
        self.assertTrue(rows[-1].get("reasoning_violation"))
        self.assertEqual(rows[-1]["lookups"], rows[-1]["hits"] + rows[-1]["misses"])

    def test_cache_model_id_env_override_shares_cache_across_urls(self) -> None:
        upstream = _CountingUpstream(lambda _n, _p: _chat_body("shared", msg_id="ns-1"))
        headers = {
            "Authorization": "Bearer sk-test",
            "Content-Type": "application/json",
            "X-MemEval-Stage": "answer",
            "X-MemEval-Cache-Profile": "exact-chat-v1",
        }
        payload = {
            "model": "DeepSeek-V4.1-Flash-1017",
            "messages": [{"role": "user", "content": "ns test"}],
        }
        other_model = {
            "model": "Judge-Model-B",
            "messages": [{"role": "user", "content": "ns test"}],
        }
        with mock.patch.dict(
            os.environ, {"MINI8_CACHE_MODEL_ID": "deepseek-v4.1-canonical"}, clear=False
        ):
            transport = rt.LocalTransport(
                upstream=upstream,
                event_log_path=self.tmp_dir / "ns-override.jsonl",
                llm_cache_mode="read-write",
            )
            r1 = transport.post_json(
                "http://host-a:8000/v1/chat/completions",
                headers=headers,
                payload=payload,
                timeout=30.0,
            )
            r2 = transport.post_json(
                "http://host-b:9000/v1/chat/completions",
                headers=headers,
                payload=payload,
                timeout=30.0,
            )
            r3 = transport.post_json(
                "http://host-b:9000/v1/chat/completions",
                headers=headers,
                payload=other_model,
                timeout=30.0,
            )
            r4 = transport.post_json(
                "http://host-b:9000/v1/chat/completions",
                headers=headers,
                payload={"messages": [{"role": "user", "content": "hi"}]},
                timeout=30.0,
            )
        self.assertEqual(r1.header("X-MemEval-Cache-Status"), "miss")
        self.assertEqual(r2.header("X-MemEval-Cache-Status"), "hit")
        self.assertEqual(r3.header("X-MemEval-Cache-Status"), "miss")
        self.assertEqual(upstream.calls, 2)
        self.assertEqual(r4.status_code, 400)
        self.assertEqual(r4.json()["error"]["code"], "invalid_cache_request")

    def test_embedding_batch_self_heals_corrupt_row(self) -> None:
        upstream = _CountingUpstream(
            lambda _n, p: json.dumps(
                {
                    "object": "list",
                    "model": p["model"],
                    "data": [
                        {"object": "embedding", "index": idx, "embedding": [float(idx + 1), 0.5]}
                        for idx, _text in enumerate(p["input"])
                    ],
                    "usage": {"prompt_tokens": 6, "total_tokens": 6},
                }
            )
        )
        transport = rt.LocalTransport(
            upstream=upstream,
            event_log_path=self.tmp_dir / "embed-events.jsonl",
            embedding_cache_mode="read-write",
            embedding_dimensions=2,
        )
        url = "http://127.0.0.1:11434/v1/embeddings"
        headers = {
            "Authorization": "Bearer ollama",
            "Content-Type": "application/json",
            "X-MemEval-Stage": "embedding",
        }
        payload = {"model": "bge-m3:567m", "input": ["alpha", "beta"]}

        with mock.patch.dict(os.environ, {"MINI8_EMBED_DIGEST": "test-digest"}, clear=False):
            r1 = transport.post_json(url, headers=headers, payload=payload, timeout=30.0)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(upstream.calls, 1)

            vec_db = self.cache_dir / "embedding-vectors.sqlite3"
            conn = sqlite3.connect(str(vec_db))
            try:
                first_key = conn.execute("SELECT key FROM vectors ORDER BY key LIMIT 1").fetchone()[
                    0
                ]
                conn.execute(
                    "UPDATE vectors SET value = ? WHERE key = ?", (b"corrupt-zlib", first_key)
                )
                conn.commit()
            finally:
                conn.close()

            r2 = transport.post_json(url, headers=headers, payload=payload, timeout=30.0)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(upstream.calls, 2)
            r3 = transport.post_json(url, headers=headers, payload=payload, timeout=30.0)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(upstream.calls, 2)


if __name__ == "__main__":
    unittest.main()
