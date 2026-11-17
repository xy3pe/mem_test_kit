"""Pure task-protocol contracts for answer, judge, and evaluation."""

from __future__ import annotations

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
class AnswerInput:
    query_id: str
    question: str
    task_family: TaskFamily
    response_contract: ResponseContract
    contexts: tuple[str, ...]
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
class JudgeInput:
    query_id: str
    question: str
    expected_answer: str
    task_family: TaskFamily
    response_contract: ResponseContract
    answer: str
    contexts: tuple[str, ...]
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.query_id or not self.question:
            raise ContractError("judge input query/question must be non-empty")
        if not isinstance(self.task_family, TaskFamily):
            raise ContractError("judge input task_family must be TaskFamily")
        if not isinstance(self.response_contract, ResponseContract):
            raise ContractError("judge input response_contract must be ResponseContract")
        if not isinstance(self.expected_answer, str) or not isinstance(self.answer, str):
            raise ContractError("judge expected_answer/answer must be strings")
        if any(not isinstance(item, str) for item in self.contexts):
            raise ContractError("judge contexts must be strings")
        _mapping(self.metadata, "judge metadata")


@dataclass(frozen=True)
class JudgeResult:
    score: float
    passed: bool
    rationale: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.score, (int, float)) or not 0 <= float(self.score) <= 1:
            raise ContractError("judge score must be between 0 and 1")
        if not isinstance(self.passed, bool):
            raise ContractError("judge passed must be boolean")
        if not isinstance(self.rationale, str):
            raise ContractError("judge rationale must be a string")
        _mapping(self.metadata, "judge result metadata")


@dataclass(frozen=True)
class ProtocolEvaluation:
    protocol_id: str
    count: int
    mean_score: float
    pass_rate: float


@dataclass(frozen=True)
class TaskBinding:
    requested_protocol: str
    resolved_protocol: str
    fallback_reason: str | None
    fallback_source: str | None
    protocol_version: str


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
    def build_judge_input(
        self,
        query: QueryCase,
        answer: AnswerResult,
        contexts: list[str] | tuple[str, ...],
    ) -> JudgeInput:
        ...

    @abstractmethod
    def parse_judge(self, raw_output: str) -> JudgeResult:
        ...

    def evaluate(self, results: list[JudgeResult] | tuple[JudgeResult, ...]) -> ProtocolEvaluation:
        if not results:
            return ProtocolEvaluation(
                protocol_id=self.protocol_id,
                count=0,
                mean_score=0.0,
                pass_rate=0.0,
            )
        return ProtocolEvaluation(
            protocol_id=self.protocol_id,
            count=len(results),
            mean_score=sum(float(item.score) for item in results) / len(results),
            pass_rate=sum(1 for item in results if item.passed) / len(results),
        )


__all__ = [
    "AnswerInput",
    "AnswerResult",
    "JudgeInput",
    "JudgeResult",
    "ProtocolEvaluation",
    "TaskBinding",
    "TaskProtocol",
]
