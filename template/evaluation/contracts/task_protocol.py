"""Pure task-protocol contracts for answer, judge, and evaluation."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .benchmark import QueryCase, ResponseContract, TaskFamily
from .specs import ContractError


def _mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContractError(f"{name} must be a mapping")
    if any(not isinstance(key, str) for key in value):
        raise ContractError(f"{name} keys must be strings")
    return value


@dataclass(frozen=True)
class PromptMessage:
    role: str
    content: str

    def __post_init__(self) -> None:
        if self.role not in {"system", "user", "assistant"}:
            raise ContractError(f"unsupported prompt role: {self.role!r}")
        if not isinstance(self.content, str) or not self.content:
            raise ContractError("prompt message content must be non-empty")


@dataclass(frozen=True)
class ModelPrompt:
    messages: tuple[PromptMessage, ...]

    def __post_init__(self) -> None:
        if not self.messages:
            raise ContractError("model prompt must contain at least one message")
        if any(not isinstance(item, PromptMessage) for item in self.messages):
            raise ContractError("model prompt messages must be PromptMessage values")


@dataclass(frozen=True)
class AnswerInput:
    query_id: str
    question: str
    task_family: TaskFamily
    response_contract: ResponseContract
    contexts: tuple[str, ...]
    rendered_context_fragments: tuple[str, ...]
    prompt: ModelPrompt
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.query_id or not self.question:
            raise ContractError("answer input query/question must be non-empty")
        if not isinstance(self.task_family, TaskFamily):
            raise ContractError("answer input task_family must be TaskFamily")
        if not isinstance(self.response_contract, ResponseContract):
            raise ContractError("answer input response_contract must be ResponseContract")
        if any(not isinstance(item, str) for item in self.contexts):
            raise ContractError("answer contexts must be strings")
        if not isinstance(self.rendered_context_fragments, tuple) or any(
            not isinstance(item, str) for item in self.rendered_context_fragments
        ):
            raise ContractError("rendered_context_fragments must be a tuple of strings")
        if not isinstance(self.prompt, ModelPrompt):
            raise ContractError("answer input prompt must be ModelPrompt")
        _mapping(self.metadata, "answer metadata")


@dataclass(frozen=True)
class AnswerResult:
    answer: str
    raw: str
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.answer, str) or not isinstance(self.raw, str):
            raise ContractError("answer/result strings are required")
        _mapping(self.metadata, "answer result metadata")


@dataclass(frozen=True)
class JudgeRequest:
    prompt: ModelPrompt
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.prompt, ModelPrompt):
            raise ContractError("judge request prompt must be ModelPrompt")
        _mapping(self.metadata, "judge request metadata")


@dataclass(frozen=True)
class JudgePlan:
    mode: str
    requests: tuple[JudgeRequest, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mode not in {"llm", "deterministic"}:
            raise ContractError(f"unsupported judge plan mode: {self.mode!r}")
        if self.mode == "llm" and not self.requests:
            raise ContractError("LLM judge plan must contain at least one request")
        if self.mode == "deterministic" and self.requests:
            raise ContractError("deterministic judge plan cannot contain LLM requests")
        if any(not isinstance(item, JudgeRequest) for item in self.requests):
            raise ContractError("judge plan requests must be JudgeRequest values")
        _mapping(self.metadata, "judge plan metadata")


@dataclass(frozen=True)
class JudgeResult:
    score: float
    passed: bool | None
    rationale: str = ""
    primary_metric_name: str = ""
    primary_metric_value: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.score, (int, float))
            or isinstance(self.score, bool)
            or not math.isfinite(float(self.score))
            or not 0 <= float(self.score) <= 1
        ):
            raise ContractError("judge score must be between 0 and 1")
        if self.passed is not None and not isinstance(self.passed, bool):
            raise ContractError("judge passed must be boolean or None")
        if not isinstance(self.primary_metric_name, str):
            raise ContractError("primary_metric_name must be a string")
        if self.primary_metric_value is not None and (
            not isinstance(self.primary_metric_value, (int, float))
            or isinstance(self.primary_metric_value, bool)
            or not math.isfinite(float(self.primary_metric_value))
            or not 0 <= float(self.primary_metric_value) <= 1
        ):
            raise ContractError(
                "primary_metric_value must be between zero and one or None"
            )
        if not isinstance(self.rationale, str):
            raise ContractError("judge rationale must be a string")
        _mapping(self.metadata, "judge result metadata")


@dataclass(frozen=True)
class ProtocolEvaluation:
    protocol_id: str
    count: int
    mean_score: float
    pass_rate: float | None


@dataclass(frozen=True)
class TaskBinding:
    requested_protocol: str
    resolved_protocol: str
    fallback_reason: str | None
    fallback_source: str | None
    protocol_version: str
    qa_prompt_profile_id: str


class TaskProtocol(ABC):
    protocol_id: str
    protocol_version: str = "1"
    response_contract: ResponseContract

    @abstractmethod
    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        """Build answer input without copying gold answer or evidence."""

    @abstractmethod
    def parse_answer(self, raw_output: str) -> AnswerResult:
        ...

    @abstractmethod
    def build_judge_plan(
        self,
        query: QueryCase,
        answer: AnswerResult,
    ) -> JudgePlan:
        """Build one deterministic decision or ordered LLM judge requests."""

    @abstractmethod
    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: tuple[str, ...],
    ) -> JudgeResult:
        ...

    def evaluate(self, results: list[JudgeResult] | tuple[JudgeResult, ...]) -> ProtocolEvaluation:
        if not results:
            return ProtocolEvaluation(
                protocol_id=self.protocol_id,
                count=0,
                mean_score=0.0,
                pass_rate=None,
            )
        passed = [item.passed for item in results if item.passed is not None]
        return ProtocolEvaluation(
            protocol_id=self.protocol_id,
            count=len(results),
            mean_score=sum(float(item.score) for item in results) / len(results),
            pass_rate=(
                sum(1 for item in passed if item) / len(passed)
                if passed
                else None
            ),
        )


__all__ = [
    "AnswerInput",
    "AnswerResult",
    "JudgePlan",
    "JudgeRequest",
    "ModelPrompt",
    "PromptMessage",
    "JudgeResult",
    "ProtocolEvaluation",
    "TaskBinding",
    "TaskProtocol",
]
