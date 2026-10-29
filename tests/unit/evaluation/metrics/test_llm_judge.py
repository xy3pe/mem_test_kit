import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from template.evaluation.metrics.llm_judge import (
    GENERIC_PROMPT_PROFILE,
    LONGMEMEVAL_PROMPT_PROFILE,
    LLMJudge,
)
from template.evaluation.model_access.common_call import (
    FailureClass,
    ModelCallError,
    current_model_call_context,
)


class _ScriptedChat:
    def __init__(self, *outputs: str) -> None:
        self.outputs = list(outputs)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, system_prompt: str, user_prompt: str) -> str:
        self.calls.append((system_prompt, user_prompt))
        return self.outputs.pop(0)


class LLMJudgeTests(unittest.TestCase):
    def test_explicit_wrong_verdict_remains_a_zero_score(self) -> None:
        judge = LLMJudge(
            chat=lambda _system, _user: "model answer",
            judge_chat=lambda _system, _user: '{"label": "WRONG", "reasoning": "no"}',
            prompt_profile=GENERIC_PROMPT_PROFILE,
        )

        score, record = judge.judge_answer(
            {
                "question": "question",
                "gold_answer": "gold",
                "model_answer": "model answer",
            },
            {},
        )

        self.assertEqual(score, 0.0)
        self.assertIs(record["judge_parsed"], False)

    def test_generic_unparseable_verdict_fails_without_retry_or_score(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            audit = Path(temporary) / "api_audit.jsonl"
            judge_chat = _ScriptedChat("unreadable verdict that must not leak")
            judge = LLMJudge(
                chat=lambda _system, _user: "model answer",
                judge_chat=judge_chat,
                prompt_profile=GENERIC_PROMPT_PROFILE,
            )

            with patch.dict(os.environ, {"LME_CLIENT_API_AUDIT_PATH": str(audit)}):
                with self.assertRaises(ModelCallError) as raised:
                    judge.score_cutoffs(
                        "question",
                        "gold",
                        ["memory"],
                        {"answer_cutoff": 1, "answer_cutoffs": "1"},
                    )

            self.assertEqual(
                raised.exception.failure_class,
                FailureClass.PARSE_FAILURE,
            )
            self.assertEqual(len(judge_chat.calls), 1)
            self.assertEqual(judge.records, [])
            rows = [
                json.loads(line)
                for line in audit.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["event"], "protocol_failure")
            self.assertEqual(rows[0]["stage"], "judge")
            self.assertEqual(rows[0]["failure_class"], "parse_failure")
            self.assertEqual(rows[0]["reason"], "unparseable_judge_verdict")
            self.assertIn("input_sha256", rows[0])
            self.assertIn("output_sha256", rows[0])
            self.assertTrue(rows[0]["correlation_id"])
            self.assertNotIn("unreadable verdict", audit.read_text(encoding="utf-8"))

    def test_answer_cutoff_binds_only_sessions_sent_to_model(self) -> None:
        contexts = []

        def answer_chat(_system: str, _user: str) -> str:
            contexts.append(current_model_call_context())
            return "model answer"

        judge = LLMJudge(
            chat=answer_chat,
            judge_chat=lambda _system, _user: '{"label": "CORRECT"}',
            prompt_profile=GENERIC_PROMPT_PROFILE,
        )
        judge.answer_cutoff(
            "question",
            "gold",
            ["s1 memory", "s2 memory", "s3 memory"],
            {
                "query_id": "q1",
                "question_type": "multi-session",
                "answer_session_ids": "s2,s3",
                "context_session_ids": [["s1"], ["s2"], ["s3"]],
            },
            2,
        )
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0].context_session_ids, ("s1", "s2"))
        self.assertEqual(contexts[0].answer_session_ids, ("s2", "s3"))
        self.assertEqual(contexts[0].session_attribution, "context_candidates")
        self.assertTrue(contexts[0].context_contains_answer_session)

    def test_longmemeval_unparseable_verdict_fails_without_retry(self) -> None:
        judge_chat = _ScriptedChat("neither a verdict nor valid JSON")
        judge = LLMJudge(
            chat=lambda _system, _user: "model answer",
            judge_chat=judge_chat,
            prompt_profile=LONGMEMEVAL_PROMPT_PROFILE,
        )

        with self.assertRaises(ModelCallError) as raised:
            judge.score_cutoffs(
                "question",
                "gold",
                ["memory"],
                {
                    "answer_cutoff": 1,
                    "answer_cutoffs": "1",
                    "query_id": "q1",
                    "question_type": "single-session-user",
                    "question_date": "2026-10-27",
                },
            )

        self.assertEqual(raised.exception.failure_class, FailureClass.PARSE_FAILURE)
        self.assertEqual(len(judge_chat.calls), 1)
        self.assertEqual(judge.records, [])


if __name__ == "__main__":
    unittest.main()
