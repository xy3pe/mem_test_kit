"""Unit tests for ``TaskProtocolRunner`` execution and usage aggregation."""

from __future__ import annotations

import unittest
from dataclasses import replace
from typing import Any

from mem_eval.common.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from mem_eval.common.contracts.task_protocol import AnswerInput, TaskBinding
from mem_eval.model_access.dataset_protocols.locomo_refined import LoCoMoRefinedProtocol
from mem_eval.model_access.dataset_protocols.personamem import PersonaMemMCQProtocol
from mem_eval.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
    get_qa_prompt_profile,
)
from mem_eval.model_access.llm_call import LLMResult
from mem_eval.model_access.task_protocol_runner import TaskProtocolRunner


class FakeAdapter:
    def __init__(self, results: list[LLMResult]) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[dict[str, str]], dict[str, Any]]] = []

    def chat_result(self, messages: list[dict[str, str]], **options: object) -> LLMResult:
        self.calls.append((messages, dict(options)))
        return self.results.pop(0)


def _result(
    content: str,
    *,
    cache_status: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> LLMResult:
    return LLMResult(
        content=content,
        usage={"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        correlation_id="corr",
        cache_status=cache_status,
        attempts=1,
    )


def _query() -> QueryCase:
    return QueryCase(
        query_id="q1",
        history_id="h1",
        question="Where did Ada travel?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="4",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="locomo-refined-v1.0.0",
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
            reference_answers=("Aurora",),
        ),
    )


class TaskProtocolRunnerTests(unittest.TestCase):
    def test_executes_source_native_answer_and_judge(self) -> None:
        query = _query()
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", DAILY_NATIVE_PROFILE_ID)
        )
        binding = TaskBinding(
            requested_protocol=protocol.protocol_id,
            resolved_protocol=protocol.protocol_id,
            fallback_reason=None,
            fallback_source=None,
            protocol_version=protocol.protocol_version,
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
        )
        answer = FakeAdapter(
            [_result("Aurora", cache_status="miss", prompt_tokens=10, completion_tokens=2)]
        )
        judge = FakeAdapter(
            [
                _result(
                    '{"label":"CORRECT"}',
                    cache_status="hit",
                    prompt_tokens=20,
                    completion_tokens=3,
                )
            ]
        )

        execution = TaskProtocolRunner(
            protocol=protocol,
            binding=binding,
            answer_adapter=answer,  # type: ignore[arg-type]
            judge_adapter=judge,  # type: ignore[arg-type]
        ).execute(
            query,
            ["Ada traveled to the French capital."],
            observe_answer_input=lambda _answer_input: None,
        )

        self.assertEqual(execution.answer.answer, "Aurora")
        self.assertTrue(execution.judge.passed)
        self.assertEqual(execution.cache_status, "unknown")
        self.assertEqual(execution.upstream_requests, 1)
        self.assertEqual(execution.prompt_tokens, 30)
        self.assertEqual(execution.completion_tokens, 5)
        self.assertNotIn("Aurora", answer.calls[0][0][0]["content"])
        self.assertIn("Gold answer", judge.calls[0][0][1]["content"])
        self.assertNotIn("Ada traveled to the French capital", judge.calls[0][0][1]["content"])

    def test_multiple_reference_judges_are_aggregated(self) -> None:
        query = replace(
            _query(),
            evaluation=replace(
                _query().evaluation,
                reference_answers=("Paris", "the French capital"),
            ),
        )
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", DAILY_NATIVE_PROFILE_ID)
        )
        binding = TaskBinding(
            requested_protocol=protocol.protocol_id,
            resolved_protocol=protocol.protocol_id,
            fallback_reason=None,
            fallback_source=None,
            protocol_version=protocol.protocol_version,
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
        )
        answer = FakeAdapter(
            [_result("Lyon", cache_status="miss", prompt_tokens=1, completion_tokens=1)]
        )
        judge = FakeAdapter(
            [
                _result(
                    '{"label":"WRONG"}',
                    cache_status="miss",
                    prompt_tokens=2,
                    completion_tokens=1,
                ),
                _result(
                    '{"label":"CORRECT"}',
                    cache_status="miss",
                    prompt_tokens=3,
                    completion_tokens=1,
                ),
            ]
        )
        execution = TaskProtocolRunner(
            protocol=protocol,
            binding=binding,
            answer_adapter=answer,  # type: ignore[arg-type]
            judge_adapter=judge,  # type: ignore[arg-type]
        ).execute(query, ["retrieved"], observe_answer_input=lambda _answer_input: None)
        self.assertTrue(execution.judge.passed)
        self.assertEqual(len(execution.judge_outputs), 2)
        self.assertEqual(execution.prompt_tokens, 6)
        self.assertEqual(execution.upstream_requests, 3)

    def test_deterministic_judge_calls_no_model(self) -> None:
        query = QueryCase(
            query_id="persona-q1",
            history_id="persona-h1",
            question="What drink?",
            canonical_family=TaskFamily.PREFERENCE_PERSONALIZATION,
            raw_family="neutral_preferences",
            response_contract=ResponseContract.MCQ4,
            evaluation=EvaluationSpec(
                profile_id="personamem-v2-official-mcq",
                qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
                reference_answers=("tea",),
                answer_options=("tea", "coffee", "juice", "water"),
                metadata={"correct_option_letter": "A"},
            ),
        )
        protocol = PersonaMemMCQProtocol(
            get_qa_prompt_profile("personamem", DAILY_NATIVE_PROFILE_ID)
        )
        binding = TaskBinding(
            requested_protocol=protocol.protocol_id,
            resolved_protocol=protocol.protocol_id,
            fallback_reason=None,
            fallback_source=None,
            protocol_version=protocol.protocol_version,
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
        )
        answer = FakeAdapter(
            [_result("Final Answer: A", cache_status="miss", prompt_tokens=1, completion_tokens=1)]
        )
        judge = FakeAdapter([])
        execution = TaskProtocolRunner(
            protocol=protocol,
            binding=binding,
            answer_adapter=answer,  # type: ignore[arg-type]
            judge_adapter=judge,  # type: ignore[arg-type]
        ).execute(query, ["I like tea."], observe_answer_input=lambda _answer_input: None)
        self.assertTrue(execution.judge.passed)
        self.assertEqual(execution.judge_outputs, ())
        self.assertEqual(judge.calls, [])

    def test_both_cache_hits_are_reported_as_hit(self) -> None:
        query = _query()
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", DAILY_NATIVE_PROFILE_ID)
        )
        binding = TaskBinding(
            requested_protocol=protocol.protocol_id,
            resolved_protocol=protocol.protocol_id,
            fallback_reason=None,
            fallback_source=None,
            protocol_version=protocol.protocol_version,
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
        )
        answer = FakeAdapter(
            [_result("Paris", cache_status="hit", prompt_tokens=1, completion_tokens=1)]
        )
        judge = FakeAdapter(
            [
                _result(
                    '{"label":"CORRECT"}',
                    cache_status="hit",
                    prompt_tokens=1,
                    completion_tokens=1,
                )
            ]
        )

        execution = TaskProtocolRunner(
            protocol=protocol,
            binding=binding,
            answer_adapter=answer,  # type: ignore[arg-type]
            judge_adapter=judge,  # type: ignore[arg-type]
        ).execute(query, ["Paris"], observe_answer_input=lambda _answer_input: None)

        self.assertEqual(execution.cache_status, "hit")
        self.assertEqual(execution.upstream_requests, 0)

    def test_answer_input_observer_runs_before_model_and_keeps_prompt(self) -> None:
        query = _query()
        protocol = LoCoMoRefinedProtocol(
            get_qa_prompt_profile("locomo_refined", DAILY_NATIVE_PROFILE_ID)
        )
        binding = TaskBinding(
            requested_protocol=protocol.protocol_id,
            resolved_protocol=protocol.protocol_id,
            fallback_reason=None,
            fallback_source=None,
            protocol_version=protocol.protocol_version,
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
        )
        answer = FakeAdapter(
            [_result("Paris", cache_status="miss", prompt_tokens=1, completion_tokens=1)]
        )
        judge = FakeAdapter(
            [
                _result(
                    '{"label":"CORRECT"}',
                    cache_status="miss",
                    prompt_tokens=1,
                    completion_tokens=1,
                )
            ]
        )
        observed: list[AnswerInput] = []
        TaskProtocolRunner(
            protocol=protocol,
            binding=binding,
            answer_adapter=answer,  # type: ignore[arg-type]
            judge_adapter=judge,  # type: ignore[arg-type]
        ).execute(query, ["memory"], observe_answer_input=observed.append)
        self.assertEqual(observed[0].rendered_context_fragments, ("(unknown date) memory",))
        self.assertIn("(unknown date) memory", observed[0].prompt.messages[0].content)


if __name__ == "__main__":
    unittest.main()
