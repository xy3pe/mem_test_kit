"""Unit tests for ``mem_eval.engine.workers.e2e_runner`` LLM stage and judge binding."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mem_eval.engine.workers import e2e_runner
from mem_eval.model_access.common_call import CallPolicy, HttpResponse
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig
from mem_eval.model_access.llm_stage import LLMStage


class _CapturingAdapter:
    instances: list[_CapturingAdapter] = []

    def __init__(self, config: LLMAdapterConfig, *, transport: Any | None = None) -> None:
        del transport
        self.stage = config.stage
        self.policy = config.policy
        self.reasoning_effort = config.reasoning_effort
        self.thinking_enabled = config.thinking_enabled
        self.calls: list[list[dict[str, str]]] = []
        type(self).instances.append(self)

    def chat(self, messages: Sequence[dict[str, str]], **_options: object) -> str:
        self.calls.append(list(messages))
        if self.stage == LLMStage.ANSWER:
            return "model answer"
        return "yes"


class _FakeTransport:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict[str, Any]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "message": {"content": self.content},
                        "finish_reason": "stop",
                    }
                ]
            }
        ).encode("utf-8")
        return HttpResponse(
            200,
            {"Content-Type": "application/json", "X-MemEval-Cache-Status": "bypass"},
            body,
        )


def _judge_args() -> SimpleNamespace:
    return SimpleNamespace(
        judge_model="model",
        judge_base_url="http://127.0.0.1:4000/v1",
        judge_api_key="local-token",
        answer_temperature=0.01,
        answer_max_tokens=2048,
        judge_temperature=0.0,
        judge_max_tokens=512,
        llm_timeout=17.0,
        dataset="longmemeval",
        judge_strict=False,
    )


class AnswerJudgeAdapterBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        _CapturingAdapter.instances.clear()

    def test_judge_factory_omits_reasoning_when_configuration_is_empty(self) -> None:
        config = {
            "llm_token_limit_enabled": False,
            "qa_llm_attempt_timeout_seconds": 600,
            "qa_llm_deadline_seconds": 1800,
            "qa_llm_max_attempts": 6,
            "qa_llm_backoff_seconds": [0],
            "empty_output_max_attempts": 2,
        }
        with (
            patch.object(e2e_runner, "LLMAdapter", _CapturingAdapter),
            patch.dict(
                os.environ,
                {
                    "ANSWER_JUDGE_REASONING_EFFORT": "",
                    "ANSWER_JUDGE_THINKING_ENABLED": "true",
                },
            ),
        ):
            (
                _judge,
                _token_limit_enabled,
                reasoning_effort,
                thinking_enabled,
            ) = e2e_runner._build_judge(_judge_args(), config.get)  # pylint: disable=protected-access
        self.assertIsNone(reasoning_effort)
        self.assertTrue(thinking_enabled)
        self.assertEqual(
            [adapter.reasoning_effort for adapter in _CapturingAdapter.instances],
            [None, None],
        )
        self.assertEqual(
            [adapter.thinking_enabled for adapter in _CapturingAdapter.instances],
            [True, True],
        )

    def test_judge_factory_disables_thinking_for_both_stages(self) -> None:
        config = {
            "llm_token_limit_enabled": False,
            "qa_llm_attempt_timeout_seconds": 600,
            "qa_llm_deadline_seconds": 1800,
            "qa_llm_max_attempts": 6,
            "qa_llm_backoff_seconds": [0],
            "empty_output_max_attempts": 2,
        }
        with (
            patch.object(e2e_runner, "LLMAdapter", _CapturingAdapter),
            patch.dict(
                os.environ,
                {
                    "ANSWER_JUDGE_REASONING_EFFORT": "",
                    "ANSWER_JUDGE_THINKING_ENABLED": "false",
                },
            ),
        ):
            (
                _judge,
                _token_limit_enabled,
                _reasoning_effort,
                thinking_enabled,
            ) = e2e_runner._build_judge(_judge_args(), config.get)  # pylint: disable=protected-access
        self.assertFalse(thinking_enabled)
        self.assertEqual(
            [adapter.thinking_enabled for adapter in _CapturingAdapter.instances],
            [False, False],
        )

    def test_disabled_thinking_rejects_reasoning_effort(self) -> None:
        config = {"llm_token_limit_enabled": False}
        with (
            patch.dict(
                os.environ,
                {
                    "ANSWER_JUDGE_REASONING_EFFORT": "high",
                    "ANSWER_JUDGE_THINKING_ENABLED": "false",
                },
            ),
            self.assertRaisesRegex(ValueError, "must be empty"),
        ):
            e2e_runner._build_judge(_judge_args(), config.get)  # pylint: disable=protected-access

    def test_memory_store_reuse_arguments_must_be_paired(self) -> None:
        paired = e2e_runner._reuse_arguments(  # pylint: disable=protected-access
            SimpleNamespace(
                memory_store_reuse_result="/tmp/baseline",
                memory_store_reuse_run_id="baseline-run",
            )
        )
        self.assertIsNotNone(paired[0])
        self.assertEqual(Path(str(paired[0])).resolve(), Path("/tmp/baseline").resolve())
        self.assertEqual(paired[1], "baseline-run")

        with self.assertRaisesRegex(ValueError, "provided together"):
            e2e_runner._reuse_arguments(  # pylint: disable=protected-access
                SimpleNamespace(
                    memory_store_reuse_result="/tmp/baseline",
                    memory_store_reuse_run_id="",
                )
            )

    def test_query_rewrite_switch_is_normalized_to_boolean(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.yml"
            config.write_text(
                "memory_api:\n"
                "  query_parser:\n"
                "    default:\n"
                "      params:\n"
                '        rewrite_enabled: "${QUERY_REWRITE_ENABLED:-false}"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"QUERY_REWRITE_ENABLED": "false"}):
                _config, payload = e2e_runner._load_memory_config(str(config))  # pylint: disable=protected-access
            self.assertIs(
                payload["query_parser"]["default"]["params"]["rewrite_enabled"],
                False,
            )

            with patch.dict(os.environ, {"QUERY_REWRITE_ENABLED": "true"}):
                _config, payload = e2e_runner._load_memory_config(str(config))  # pylint: disable=protected-access
            self.assertIs(
                payload["query_parser"]["default"]["params"]["rewrite_enabled"],
                True,
            )

    def test_judge_factory_uses_distinct_stages_timeout_and_reasoning(self) -> None:
        config = {
            "llm_token_limit_enabled": False,
            "qa_llm_attempt_timeout_seconds": 600,
            "qa_llm_deadline_seconds": 1800,
            "qa_llm_max_attempts": 6,
            "qa_llm_backoff_seconds": [0],
            "empty_output_max_attempts": 2,
        }
        with (
            patch.object(e2e_runner, "LLMAdapter", _CapturingAdapter),
            patch.dict(
                os.environ,
                {
                    "ANSWER_JUDGE_REASONING_EFFORT": "high",
                    "ANSWER_JUDGE_THINKING_ENABLED": "true",
                },
            ),
        ):
            judge, token_limit_enabled, reasoning_effort, thinking_enabled = (
                e2e_runner._build_judge(_judge_args(), config.get)  # pylint: disable=protected-access
            )
            answer = judge.answer_cutoff(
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
                1,
            )
            score, _record = judge.judge_answer(
                answer,
                {
                    "query_id": "q1",
                    "question_type": "single-session-user",
                    "question_date": "2026-10-27",
                },
            )

        self.assertFalse(token_limit_enabled)
        self.assertEqual(reasoning_effort, "high")
        self.assertTrue(thinking_enabled)
        self.assertEqual(score, 1.0)
        self.assertEqual(
            [adapter.stage for adapter in _CapturingAdapter.instances],
            [LLMStage.ANSWER, LLMStage.JUDGE],
        )
        for adapter in _CapturingAdapter.instances:
            self.assertEqual(adapter.policy.attempt_timeout_seconds, 17.0)
            self.assertEqual(adapter.reasoning_effort, "high")
            self.assertTrue(adapter.thinking_enabled)
        self.assertEqual(
            [message["role"] for message in _CapturingAdapter.instances[0].calls[0]],
            ["user"],
        )
        self.assertIn(
            "Question: question",
            _CapturingAdapter.instances[0].calls[0][0]["content"],
        )

    def test_prompt_pair_bridge_calls_real_adapter_with_role_messages(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            transport = _FakeTransport("yes")
            adapter = LLMAdapter(
                LLMAdapterConfig(
                    stage=LLMStage.JUDGE,
                    model="model",
                    base_url="http://127.0.0.1:4000/v1",
                    api_key="local-token",
                    policy=CallPolicy(
                        max_attempts=1,
                        deadline_seconds=30,
                        attempt_timeout_seconds=17,
                        empty_output_max_attempts=1,
                        backoff_seconds=(0,),
                    ),
                    reasoning_effort="high",
                    audit_file=Path(temporary) / "api_audit.jsonl",
                ),
                transport=transport,
            )
            chat = e2e_runner._prompt_pair_chat(adapter)  # pylint: disable=protected-access

            self.assertEqual(chat("system", "user"), "yes")

        self.assertEqual(
            transport.calls[0]["payload"]["messages"],
            [
                {"role": "system", "content": "system"},
                {"role": "user", "content": "user"},
            ],
        )
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Stage"], "judge")
        self.assertEqual(transport.calls[0]["payload"]["reasoning_effort"], "high")
        self.assertNotIn("thinking", transport.calls[0]["payload"])
        self.assertEqual(transport.calls[0]["timeout"], 17.0)

    def test_prompt_pair_bridge_injects_disabled_thinking(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            transport = _FakeTransport("answer")
            adapter = LLMAdapter(
                LLMAdapterConfig(
                    stage=LLMStage.ANSWER,
                    model="glm-5.2",
                    base_url="http://127.0.0.1:4000/v1",
                    api_key="local-token",
                    policy=CallPolicy(
                        max_attempts=1,
                        deadline_seconds=30,
                        attempt_timeout_seconds=17,
                        empty_output_max_attempts=1,
                        backoff_seconds=(0,),
                    ),
                    thinking_enabled=False,
                    audit_file=Path(temporary) / "api_audit.jsonl",
                ),
                transport=transport,
            )

            self.assertEqual(
                e2e_runner._prompt_pair_chat(adapter)("", "user"),  # pylint: disable=protected-access
                "answer",
            )

        self.assertEqual(
            transport.calls[0]["payload"]["extra_body"],
            {"thinking": {"type": "disabled"}},
        )

    def test_prompt_pair_bridge_omits_empty_system_message(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            transport = _FakeTransport("answer")
            adapter = LLMAdapter(
                LLMAdapterConfig(
                    stage=LLMStage.ANSWER,
                    model="model",
                    base_url="http://127.0.0.1:4000/v1",
                    api_key="local-token",
                    policy=CallPolicy(
                        max_attempts=1,
                        deadline_seconds=30,
                        attempt_timeout_seconds=17,
                        empty_output_max_attempts=1,
                        backoff_seconds=(0,),
                    ),
                    audit_file=Path(temporary) / "api_audit.jsonl",
                ),
                transport=transport,
            )

            self.assertEqual(
                e2e_runner._prompt_pair_chat(adapter)("", "user"),  # pylint: disable=protected-access
                "answer",
            )

        self.assertEqual(
            transport.calls[0]["payload"]["messages"],
            [{"role": "user", "content": "user"}],
        )
        self.assertNotIn("thinking", transport.calls[0]["payload"])


class AdHocRunnerMetricSelectionTests(unittest.TestCase):
    @staticmethod
    def _metric_names(concurrency: int) -> list[str]:
        captured: dict[str, Any] = {}

        class _Runner:
            def __init__(self, metrics: Sequence[Any]) -> None:
                captured["metrics"] = list(metrics)

            @staticmethod
            def run(dataset: Any, **kwargs: Any) -> Any:
                del dataset, kwargs
                return SimpleNamespace()

        args = SimpleNamespace(run_store=None, concurrency=concurrency, artifact_dir=None)
        sentinels = {
            "ir_metrics": lambda **_: "ir",
            "perf_metrics": lambda: "perf",
            "qa_accuracy": lambda **_: "qa",
        }
        with (
            patch.object(e2e_runner, "Runner", _Runner),
            patch.multiple(e2e_runner, **sentinels),
        ):
            e2e_runner._execute_evaluation(  # pylint: disable=protected-access
                args, SimpleNamespace(), None, None, ({}, (10,), None, None)
            )
        return captured["metrics"]

    def test_perf_metrics_only_for_sequential_ad_hoc_runs(self) -> None:
        self.assertEqual(self._metric_names(1), ["ir", "perf", "qa"])
        self.assertEqual(self._metric_names(4), ["ir", "qa"])


if __name__ == "__main__":
    unittest.main()
