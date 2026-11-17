"""Execute one canonical task protocol through staged LLM adapters."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..contracts.benchmark import QueryCase
from ..contracts.task_protocol import AnswerResult, JudgeResult, TaskBinding, TaskProtocol
from .common_call import ModelCallContext, model_call_boundary
from .llm_adapter import LLMAdapter
from .llm_call import LLMResult


@dataclass(frozen=True)
class ProtocolExecution:
    protocol_id: str
    binding: TaskBinding
    answer: AnswerResult
    judge: JudgeResult
    answer_raw: str
    judge_raw: str
    cache_status: str
    prompt_tokens: int
    completion_tokens: int
    upstream_requests: int
    answer_latency_ms: float
    judge_latency_ms: float


def _usage_tokens(result: LLMResult) -> tuple[int, int]:
    prompt = result.usage.get("prompt_tokens", 0)
    completion = result.usage.get("completion_tokens", 0)
    return int(prompt or 0), int(completion or 0)


def _combined_cache_status(answer: str, judge: str) -> str:
    statuses = {answer, judge}
    if statuses == {"hit"}:
        return "hit"
    if statuses == {"miss"}:
        return "miss"
    if "bypass" in statuses:
        return "bypass"
    return "unknown"


def _format_contexts(contexts: Sequence[str]) -> str:
    return "\n\n".join(
        f"[memory-{index}]\n{content}"
        for index, content in enumerate(contexts, start=1)
    ) or "(no memories retrieved)"


def _answer_messages(
    question: str,
    contexts: Sequence[str],
    question_time: str | None,
    metadata: Mapping[str, Any],
) -> list[object]:
    system = (
        "Answer the user's question using only the supplied memories. "
        "Do not invent unsupported facts. Return only the final answer."
    )
    time_line = f"Question time: {question_time}\n" if question_time else ""
    response_contract = str(metadata.get("response_contract", ""))
    contract_line = (
        f"Response contract: {response_contract}\n"
        if response_contract
        else ""
    )
    user = (
        f"{time_line}{contract_line}"
        f"Memories:\n{_format_contexts(contexts)}\n\n"
        f"Task:\n{question}"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _judge_messages(
    question: str,
    expected_answer: str,
    answer: str,
    contexts: Sequence[str],
    instruction: str,
) -> list[object]:
    system = (
        "You are a strict evaluator for a long-term memory benchmark. "
        "Judge the model answer against the expected answer and evidence. "
        "Return JSON only."
    )
    user = (
        f"Judge instruction:\n{instruction}\n\n"
        f"Question:\n{question}\n\n"
        f"Expected answer:\n{expected_answer}\n\n"
        f"Model answer:\n{answer}\n\n"
        f"Retrieved evidence:\n{_format_contexts(contexts)}\n\n"
        'Return exactly: {"score": 0 or 1, "passed": true or false, '
        '"rationale": "brief reason"}'
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


class TaskProtocolRunner:
    """Build inputs, call business adapters, and parse canonical results."""

    def __init__(
        self,
        *,
        protocol: TaskProtocol,
        binding: TaskBinding,
        answer_adapter: LLMAdapter,
        judge_adapter: LLMAdapter,
    ) -> None:
        self.protocol = protocol
        self.binding = binding
        self.answer_adapter = answer_adapter
        self.judge_adapter = judge_adapter

    def execute(
        self,
        query: QueryCase,
        contexts: Sequence[str],
        *,
        context_session_ids: Sequence[Sequence[str]] = (),
    ) -> ProtocolExecution:
        answer_input = self.protocol.build_answer_input(query, contexts)
        answer_context = ModelCallContext.from_environment(
            query_id=query.query_id,
            answer_session_ids=query.answer_session_ids,
            context_session_ids=tuple(
                session_id
                for row in context_session_ids
                for session_id in row
            ),
            metadata={
                **{str(key): str(value) for key, value in query.metadata.items()},
                "source_id": str(query.metadata.get("source_id", "")),
                "canonical_family": query.canonical_family.value,
                "protocol_id": self.protocol.protocol_id,
            },
        ).with_correlation_id()
        answer_started = time.monotonic()
        with model_call_boundary(answer_context):
            answer_result = self.answer_adapter.chat_result(
                _answer_messages(
                    answer_input.question,
                    answer_input.contexts,
                    query.question_time,
                    {
                        "response_contract": query.response_contract.value,
                    },
                )
            )
        answer_latency_ms = (time.monotonic() - answer_started) * 1000.0
        parsed_answer = self.protocol.parse_answer(answer_result.content)

        judge_input = self.protocol.build_judge_input(
            query, parsed_answer, contexts
        )
        judge_instruction = str(
            judge_input.metadata.get("judge_instruction", "")
        )
        judge_context = answer_context.with_correlation_id()
        judge_started = time.monotonic()
        with model_call_boundary(judge_context):
            judge_result = self.judge_adapter.chat_result(
                _judge_messages(
                    judge_input.question,
                    judge_input.expected_answer,
                    judge_input.answer,
                    judge_input.contexts,
                    judge_instruction,
                )
            )
        judge_latency_ms = (time.monotonic() - judge_started) * 1000.0
        parsed_judge = self.protocol.parse_judge(judge_result.content)

        answer_prompt_tokens, answer_completion_tokens = _usage_tokens(
            answer_result
        )
        judge_prompt_tokens, judge_completion_tokens = _usage_tokens(judge_result)
        answer_upstream_requests = (
            0 if answer_result.cache_status == "hit" else answer_result.attempts
        )
        judge_upstream_requests = (
            0 if judge_result.cache_status == "hit" else judge_result.attempts
        )
        return ProtocolExecution(
            protocol_id=self.protocol.protocol_id,
            binding=self.binding,
            answer=parsed_answer,
            judge=parsed_judge,
            answer_raw=answer_result.content,
            judge_raw=judge_result.content,
            cache_status=_combined_cache_status(
                answer_result.cache_status, judge_result.cache_status
            ),
            prompt_tokens=answer_prompt_tokens + judge_prompt_tokens,
            completion_tokens=(
                answer_completion_tokens + judge_completion_tokens
            ),
            upstream_requests=answer_upstream_requests + judge_upstream_requests,
            answer_latency_ms=answer_latency_ms,
            judge_latency_ms=judge_latency_ms,
        )


__all__ = ["ProtocolExecution", "TaskProtocolRunner"]
