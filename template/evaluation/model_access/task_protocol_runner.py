"""Execute one canonical task protocol through staged LLM adapters."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Sequence

from ..contracts.benchmark import QueryCase
from ..contracts.task_protocol import (
    AnswerResult,
    AnswerInput,
    JudgeResult,
    ModelPrompt,
    TaskBinding,
    TaskProtocol,
)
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
    judge_outputs: tuple[str, ...]
    cache_status: str
    prompt_tokens: int
    completion_tokens: int
    upstream_requests: int
    answer_latency_ms: float
    judge_latency_ms: float
    has_cache_hit: bool = False


def _usage_tokens(result: LLMResult) -> tuple[int, int]:
    prompt = result.usage.get("prompt_tokens", 0)
    completion = result.usage.get("completion_tokens", 0)
    return int(prompt or 0), int(completion or 0)


def _combined_cache_status(answer: str, judges: Sequence[str]) -> str:
    statuses = {answer, *judges}
    if statuses == {"hit"}:
        return "hit"
    if statuses == {"miss"}:
        return "miss"
    if "bypass" in statuses:
        return "bypass"
    return "unknown"


def _adapter_messages(prompt: ModelPrompt) -> list[dict[str, str]]:
    return [
        {"role": message.role, "content": message.content}
        for message in prompt.messages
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
        observe_answer_input: Callable[[AnswerInput], None],
    ) -> ProtocolExecution:
        answer_input = self.protocol.build_answer_input(query, contexts)
        observe_answer_input(answer_input)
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
                _adapter_messages(answer_input.prompt)
            )
        answer_latency_ms = (time.monotonic() - answer_started) * 1000.0
        parsed_answer = self.protocol.parse_answer(answer_result.content)

        judge_plan = self.protocol.build_judge_plan(query, parsed_answer)
        judge_context = answer_context.with_correlation_id()
        judge_started = time.monotonic()
        judge_results: list[LLMResult] = []
        for request in judge_plan.requests:
            with model_call_boundary(judge_context):
                judge_results.append(
                    self.judge_adapter.chat_result(
                        _adapter_messages(request.prompt)
                    )
                )
        judge_latency_ms = (time.monotonic() - judge_started) * 1000.0
        judge_outputs = tuple(item.content for item in judge_results)
        parsed_judge = self.protocol.parse_judge_results(
            query,
            parsed_answer,
            judge_plan,
            judge_outputs,
        )

        answer_prompt_tokens, answer_completion_tokens = _usage_tokens(
            answer_result
        )
        judge_prompt_tokens = 0
        judge_completion_tokens = 0
        for item in judge_results:
            prompt_tokens, completion_tokens = _usage_tokens(item)
            judge_prompt_tokens += prompt_tokens
            judge_completion_tokens += completion_tokens
        answer_upstream_requests = (
            0 if answer_result.cache_status == "hit" else answer_result.attempts
        )
        judge_upstream_requests = sum(
            0 if item.cache_status == "hit" else item.attempts
            for item in judge_results
        )
        return ProtocolExecution(
            protocol_id=self.protocol.protocol_id,
            binding=self.binding,
            answer=parsed_answer,
            judge=parsed_judge,
            answer_raw=answer_result.content,
            judge_outputs=judge_outputs,
            cache_status=_combined_cache_status(
                answer_result.cache_status,
                tuple(item.cache_status for item in judge_results),
            ),
            prompt_tokens=answer_prompt_tokens + judge_prompt_tokens,
            completion_tokens=(
                answer_completion_tokens + judge_completion_tokens
            ),
            upstream_requests=answer_upstream_requests + judge_upstream_requests,
            answer_latency_ms=answer_latency_ms,
            judge_latency_ms=judge_latency_ms,
            has_cache_hit=(
                answer_result.cache_status == "hit"
                or any(item.cache_status == "hit" for item in judge_results)
            ),
        )


__all__ = ["ProtocolExecution", "TaskProtocolRunner"]
