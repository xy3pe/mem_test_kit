"""Unit tests for the QA Answer/Judge adapter factory."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from mem_eval.model_access import qa_adapter_factory
from mem_eval.model_access.llm_adapter import LLMAdapterConfig
from mem_eval.model_access.llm_stage import LLMStage


class _Adapter:
    def __init__(self, config: LLMAdapterConfig) -> None:
        self.config = config


class QAAdapterFactoryTests(unittest.TestCase):
    def test_builds_answer_and_judge_with_same_frozen_qa_policy(self) -> None:
        environment = {
            "ANSWER_JUDGE_MODEL": "GLM-5.2",
            "JUDGE_MODEL": "",
            "JUDGE_BASE_URL": "http://127.0.0.1:18939/v1",
            "JUDGE_API_KEY": "mem-eval-qa",
            "ANSWER_JUDGE_THINKING_ENABLED": "false",
            "ANSWER_JUDGE_REASONING_EFFORT": "",
            "ANSWER_MAX_TOKENS": "16384",
            "JUDGE_MAX_TOKENS": "4096",
        }
        payload = {
            "globals": {
                "llm_token_limit_enabled": False,
                "qa_llm_max_attempts": 6,
                "qa_llm_deadline_seconds": 1800,
                "qa_llm_attempt_timeout_seconds": 600,
                "qa_llm_backoff_seconds": [1, 2, 4, 8],
            }
        }
        audit_file = Path("/tmp/replay-api-audit.jsonl")
        with (
            patch.dict(os.environ, environment, clear=False),
            patch.object(qa_adapter_factory, "LLMAdapter", _Adapter),
        ):
            answer, judge = qa_adapter_factory.build_qa_adapters(
                payload,
                timeout_seconds=120,
                audit_file=audit_file,
            )

        self.assertEqual(answer.config.stage, LLMStage.ANSWER)
        self.assertEqual(judge.config.stage, LLMStage.JUDGE)
        for adapter in (answer, judge):
            self.assertEqual(adapter.config.model, "GLM-5.2")
            self.assertEqual(adapter.config.base_url, environment["JUDGE_BASE_URL"])
            self.assertEqual(adapter.config.api_key, "mem-eval-qa")
            self.assertFalse(adapter.config.thinking_enabled)
            self.assertIsNone(adapter.config.reasoning_effort)
            self.assertFalse(adapter.config.token_limit_enabled)
            self.assertEqual(adapter.config.audit_file, audit_file)
            self.assertEqual(adapter.config.policy.max_attempts, 6)
            self.assertEqual(adapter.config.policy.attempt_timeout_seconds, 120)
        self.assertEqual(answer.config.default_max_tokens, 16384)
        self.assertEqual(judge.config.default_max_tokens, 4096)

    def test_rejects_reasoning_effort_when_thinking_is_disabled(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "ANSWER_JUDGE_MODEL": "GLM-5.2",
                    "JUDGE_BASE_URL": "http://127.0.0.1:18939/v1",
                    "JUDGE_API_KEY": "mem-eval-qa",
                    "ANSWER_JUDGE_THINKING_ENABLED": "false",
                    "ANSWER_JUDGE_REASONING_EFFORT": "high",
                },
                clear=False,
            ),
            self.assertRaisesRegex(ValueError, "must be empty"),
        ):
            qa_adapter_factory.build_qa_adapters(
                {"globals": {"llm_token_limit_enabled": False}},
                timeout_seconds=120,
            )


if __name__ == "__main__":
    unittest.main()
