"""Unit tests for the LoCoMo Answer/Judge stage-dispatching facade."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.model_access.common_call import (
    CallPolicy,
    ContentPolicyRejected,
    HttpResponse,
    content_policy_was_blocked,
)
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig
from mem_eval.model_access.llm_stage import LLMStage
from mem_eval.model_access.locomo_qa import (
    LoCoMoQABuildOptions,
    LoCoMoQAFacade,
    _reasoning_effort_from_environment,
    build_qa_adapters,
)


class _RecordingAdapter:
    def __init__(self, stage: LLMStage) -> None:
        self.stage = stage
        self.calls: list[tuple[list[object], dict[str, object]]] = []

    def chat(self, messages: list[object], **options: object) -> str:
        self.calls.append((messages, dict(options)))
        return self.stage.value


class _ContentFilterThenSuccessTransport:
    def __init__(self) -> None:
        self.calls = 0

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        del url, headers, payload, timeout
        self.calls += 1
        if self.calls == 1:
            choice = {"message": {"content": ""}, "finish_reason": "content_filter"}
        else:
            choice = {"message": {"content": "recovered"}, "finish_reason": "stop"}
        body = json.dumps(
            {"choices": [choice], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        ).encode()
        return HttpResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=body,
        )


class LoCoMoQAFacadeTests(unittest.TestCase):
    def test_answer_judge_reasoning_defaults_to_legacy_low_effort(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_reasoning_effort_from_environment(), "low")

    def test_empty_answer_judge_reasoning_remains_explicitly_disabled(self) -> None:
        with patch.dict(os.environ, {"ANSWER_JUDGE_REASONING_EFFORT": ""}, clear=True):
            self.assertIsNone(_reasoning_effort_from_environment())

    def test_dispatches_generate_and_validate_to_distinct_stages(self) -> None:
        phase = "generate"
        answer = _RecordingAdapter(LLMStage.ANSWER)
        judge = _RecordingAdapter(LLMStage.JUDGE)
        facade = LoCoMoQAFacade(answer=answer, judge=judge, phase_getter=lambda: phase)

        self.assertEqual(facade.chat([{"role": "user", "content": "q"}]), "answer")
        phase = "validate"
        self.assertEqual(facade.chat([{"role": "user", "content": "judge"}]), "judge")
        self.assertEqual(len(answer.calls), 1)
        self.assertEqual(len(judge.calls), 1)

    def test_content_filter_does_not_leak_to_the_next_locomo_call(self) -> None:
        phase = "generate"
        transport = _ContentFilterThenSuccessTransport()
        with tempfile.TemporaryDirectory() as temporary:
            adapter = LLMAdapter(
                LLMAdapterConfig(
                    stage=LLMStage.ANSWER,
                    model="GLM-5.2",
                    base_url="http://gateway.test/v1",
                    api_key="local-token",
                    policy=CallPolicy(
                        max_attempts=1,
                        deadline_seconds=60,
                        attempt_timeout_seconds=5,
                        empty_output_max_attempts=1,
                        backoff_seconds=(0,),
                    ),
                    thinking_enabled=False,
                    audit_file=Path(temporary) / "audit.jsonl",
                ),
                transport=transport,
            )
            facade = LoCoMoQAFacade(answer=adapter, judge=adapter, phase_getter=lambda: phase)

            with self.assertRaises(ContentPolicyRejected):
                facade.chat([{"role": "user", "content": "filtered"}])
            self.assertFalse(content_policy_was_blocked())
            self.assertEqual(facade.chat([{"role": "user", "content": "next"}]), "recovered")
        self.assertEqual(transport.calls, 2)

    def test_unknown_phase_fails_closed(self) -> None:
        facade = LoCoMoQAFacade(
            answer=_RecordingAdapter(LLMStage.ANSWER),
            judge=_RecordingAdapter(LLMStage.JUDGE),
            phase_getter=lambda: "add_mem",
        )
        with self.assertRaisesRegex(RuntimeError, "unknown LoCoMo QA phase"):
            facade.chat([{"role": "user", "content": "q"}])

    def test_adapters_are_built_from_explicit_config_and_stage(self) -> None:
        config = """
memory_api:
  globals:
    llm_model: glm-5.3
    llm_base_url: http://127.0.0.1:18959/v1
    llm_api_key: mem-eval-extract
    llm_temperature: 0.01
    llm_max_tokens: 4096
    llm_token_limit_enabled: true
    llm_reasoning_effort: low
    qa_llm_max_attempts: 6
    qa_llm_deadline_seconds: 1800
    qa_llm_attempt_timeout_seconds: 120
    qa_llm_backoff_seconds: [1, 2, 4, 8]
    empty_output_max_attempts: 2
"""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.yml"
            path.write_text(config, encoding="utf-8")
            answer, judge = build_qa_adapters(
                LoCoMoQABuildOptions(
                    config_path=path,
                    default_temperature=0.01,
                    default_max_tokens=4096,
                    answer_judge_reasoning_effort="low",
                    answer_judge_thinking_enabled=True,
                    timeout_seconds=120,
                )
            )

        self.assertEqual(answer.stage, LLMStage.ANSWER)
        self.assertEqual(judge.stage, LLMStage.JUDGE)
        self.assertEqual(answer.model, "glm-5.3")
        # pylint: disable=protected-access
        self.assertEqual(answer._policy.max_attempts, 6)
        self.assertEqual(answer._policy.attempt_timeout_seconds, 120)
        self.assertEqual(judge._policy.attempt_timeout_seconds, 120)
        self.assertEqual(answer._reasoning_effort, "low")
        self.assertTrue(answer._token_limit_enabled)


if __name__ == "__main__":
    unittest.main()
