"""E2E provenance tests for content-policy rejection attribution across stages."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from mem_eval.benchmark.adapters.longmemeval import LongMemEvalDataset
from mem_eval.metrics.llm_judge import GENERIC_PROMPT_PROFILE, LLMJudge
from mem_eval.model_access.common_call import (
    CallPolicy,
    ContentPolicyRejected,
    HttpResponse,
    reset_content_policy_block,
)
from mem_eval.model_access.llm_adapter import LLMAdapter
from mem_eval.model_access.llm_stage import LLMStage
from mem_eval.sut.eval_harness import EvalHarness

pytestmark = pytest.mark.e2e


def _content_policy_response() -> HttpResponse:
    return HttpResponse(
        status_code=400,
        headers={"content-type": "application/json"},
        body=json.dumps(
            {
                "error": {
                    "type": "DashscopeException",
                    "message": "系统检测到输入或生成内容可能包含不安全或敏感内容",
                }
            }
        ).encode(),
    )


def _success_response(content: str) -> HttpResponse:
    return HttpResponse(
        status_code=200,
        headers={"content-type": "application/json"},
        body=json.dumps(
            {
                "choices": [
                    {
                        "message": {"content": content},
                        "finish_reason": "stop",
                    }
                ]
            }
        ).encode(),
    )


class _Transport:
    def __init__(self, response: HttpResponse) -> None:
        self.response = response
        self.calls = 0

    def post_json(self, url, *, headers, payload, timeout):
        _ = (url, headers, payload, timeout)
        self.calls += 1
        return self.response


class _SUT:
    def __init__(self, adapter: LLMAdapter) -> None:
        self.adapter = adapter
        self.contexts: list[tuple[str, str]] = []

    def set_extraction_context(self, sample_id: str, seed_key: str) -> None:
        self.contexts.append((sample_id, seed_key))

    def add(self, content, scope, *, tags, occurred_at, metadata):
        _ = (scope, tags, occurred_at, metadata)
        self.adapter.chat([{"role": "user", "content": content}])
        raise AssertionError("content-policy response should have raised")


def _adapter(stage: LLMStage, response: HttpResponse) -> tuple[LLMAdapter, _Transport]:
    transport = _Transport(response)
    return (
        LLMAdapter(
            stage=stage,
            model="simulated-model",
            base_url="http://gateway.test/v1",
            api_key="local-token",
            policy=CallPolicy(
                max_attempts=1,
                deadline_seconds=30,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=1,
                backoff_seconds=(0,),
            ),
            token_limit_enabled=False,
            transport=transport,
        ),
        transport,
    )


class ContentPolicySessionProvenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.incidents = self.root / "content_policy_incidents.jsonl"
        self.audit = self.root / "api_audit.jsonl"
        self.env = patch.dict(
            os.environ,
            {
                "LME_CLIENT_API_AUDIT_PATH": str(self.audit),
                "LME_CONTENT_POLICY_INCIDENTS_PATH": str(self.incidents),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        reset_content_policy_block()
        self.addCleanup(reset_content_policy_block)

    def _dataset(self) -> LongMemEvalDataset:
        path = self.root / "longmemeval.json"
        path.write_text(
            json.dumps(
                [
                    {
                        "question_id": "q1",
                        "question_type": "multi-session",
                        "question": "Where did the user work?",
                        "answer": "Example Corp",
                        "question_date": "2023/05/20 (Sat) 10:30",
                        "haystack_session_ids": ["s1", "s2"],
                        "haystack_dates": [
                            "2023/05/01 (Mon) 09:00",
                            "2023/05/02 (Tue) 09:00",
                        ],
                        "haystack_sessions": [
                            [
                                {
                                    "role": "user",
                                    "content": "I work at Example Corp",
                                    "has_answer": True,
                                }
                            ],
                            [{"role": "user", "content": "distractor"}],
                        ],
                        "answer_session_ids": ["s1"],
                    }
                ]
            ),
            encoding="utf-8",
        )
        return LongMemEvalDataset(str(path), granularity="dialogue_turn")

    def _rows(self) -> list[dict]:
        return [
            json.loads(line) for line in self.incidents.read_text(encoding="utf-8").splitlines()
        ]

    def _assert_dual_write(self) -> None:
        incident = self._rows()[0]
        audits = [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]
        audit = next(row for row in audits if row["event"] == "content_policy_rejected")
        incident.pop("timestamp")
        audit.pop("timestamp")
        self.assertEqual(audit, incident)

    def test_extraction_rejection_records_exact_answer_session(self) -> None:
        adapter, transport = _adapter(LLMStage.EXTRACT, _content_policy_response())
        sut = _SUT(adapter)
        with patch("mem_eval.sut.eval_harness.SUTAdapter", return_value=sut):
            harness = EvalHarness()

        with self.assertRaises(ContentPolicyRejected):
            harness.ingest(list(self._dataset().seeds())[:1])

        self.assertEqual(transport.calls, 1)
        row = self._rows()[0]
        self.assertEqual(row["stage"], "extract")
        self.assertEqual(row["causal_session"], "s1")
        self.assertEqual(row["session_attribution"], "exact")
        self.assertEqual(row["answer_session_ids"], ["s1"])
        self.assertTrue(row["causal_session_is_answer_session"])
        self._assert_dual_write()

    def test_answer_rejection_records_cutoff_context_sessions(self) -> None:
        adapter, transport = _adapter(LLMStage.ANSWER, _content_policy_response())
        judge = LLMJudge(
            chat=lambda _system, user: adapter.chat([{"role": "user", "content": user}]),
            prompt_profile=GENERIC_PROMPT_PROFILE,
        )
        metadata = {
            "query_id": "q1",
            "question_type": "multi-session",
            "answer_session_ids": "s2",
            "context_session_ids": [["s1"], ["s2"], ["s3"]],
        }

        with self.assertRaises(ContentPolicyRejected):
            judge.answer_cutoff(
                "question",
                "gold",
                ["s1 memory", "s2 memory", "s3 memory"],
                metadata,
                2,
            )

        self.assertEqual(transport.calls, 1)
        row = self._rows()[0]
        self.assertEqual(row["stage"], "answer")
        self.assertEqual(row["session_attribution"], "context_candidates")
        self.assertEqual(row["context_session_ids"], ["s1", "s2"])
        self.assertTrue(row["context_contains_answer_session"])
        self._assert_dual_write()

    def test_judge_rejection_uses_answer_record_context_sessions(self) -> None:
        answer_adapter, _ = _adapter(LLMStage.ANSWER, _success_response("model answer"))
        judge_adapter, transport = _adapter(LLMStage.JUDGE, _content_policy_response())
        judge = LLMJudge(
            chat=lambda _system, user: answer_adapter.chat([{"role": "user", "content": user}]),
            judge_chat=lambda _system, user: judge_adapter.chat(
                [{"role": "user", "content": user}]
            ),
            prompt_profile=GENERIC_PROMPT_PROFILE,
        )

        with self.assertRaises(ContentPolicyRejected):
            judge.judge_answer(
                {
                    "question": "question",
                    "gold_answer": "gold",
                    "model_answer": "model answer",
                    "answer_cutoff": 2,
                    "context_session_ids": [["s1"], ["s2"]],
                },
                {
                    "query_id": "q1",
                    "question_type": "multi-session",
                    "answer_session_ids": "s2",
                },
            )

        self.assertEqual(transport.calls, 1)
        row = self._rows()[0]
        self.assertEqual(row["stage"], "judge")
        self.assertEqual(row["context_session_ids"], ["s1", "s2"])
        self.assertTrue(row["context_contains_answer_session"])
        self._assert_dual_write()


if __name__ == "__main__":
    unittest.main()
