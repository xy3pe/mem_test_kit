"""Strict configuration for selecting one memory-system implementation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from ..contracts.sut import SUTSpec


COMPARISON_TOP_NS = (100,)


class SUTConfigError(ValueError):
    pass


@dataclass(frozen=True)
class SUTRuntimeConfig:
    spec: SUTSpec
    transport: str
    base_url: str
    token_env: str
    timeout_seconds: float

    def token(self) -> str:
        return os.getenv(self.token_env, "") if self.token_env else ""


@dataclass(frozen=True)
class EvaluatorComparisonConfig:
    profile_id: str
    top_ns: tuple[int, ...]
    retrieval_input: str
    context_tokenizer: str
    answer_model: str
    judge_model: str


def _only(data: Mapping[str, Any], allowed: set[str], name: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise SUTConfigError(f"{name} has unknown fields: {sorted(unknown)}")


def load_sut_config(path: str | Path) -> SUTRuntimeConfig:
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise SUTConfigError("SUT config must be a mapping")
    _only(payload, {"schema_version", "sut", "runtime"}, "SUT config")
    if payload.get("schema_version") != 1:
        raise SUTConfigError("SUT config schema_version must be 1")
    sut = payload.get("sut")
    runtime = payload.get("runtime")
    if not isinstance(sut, Mapping) or not isinstance(runtime, Mapping):
        raise SUTConfigError("SUT config requires sut and runtime mappings")
    _only(sut, {"kind", "repository", "commit", "adapter_contract", "semantic_config_sha256"}, "sut")
    _only(runtime, {"transport", "base_url", "token_env", "timeout_seconds"}, "runtime")
    if runtime.get("transport") != "http":
        raise SUTConfigError("the only production transport is mem2-sut-v1 HTTP")
    return SUTRuntimeConfig(
        spec=SUTSpec(
            kind=str(sut["kind"]),
            repository=str(sut["repository"]),
            commit=str(sut["commit"]),
            adapter_contract=str(sut.get("adapter_contract", "mem2-sut-v1")),
            semantic_config_sha256=str(sut["semantic_config_sha256"]),
        ),
        transport="http",
        base_url=str(runtime["base_url"]),
        token_env=str(runtime.get("token_env", "")),
        timeout_seconds=float(runtime["timeout_seconds"]),
    )


def load_evaluator_config(path: str | Path) -> EvaluatorComparisonConfig:
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise SUTConfigError("evaluator config must be a mapping")
    _only(payload, {"schema_version", "comparison", "answer", "judge"}, "evaluator config")
    if payload.get("schema_version") != 1:
        raise SUTConfigError("evaluator config schema_version must be 1")
    comparison = payload.get("comparison")
    answer = payload.get("answer")
    judge = payload.get("judge")
    if not all(isinstance(item, Mapping) for item in (comparison, answer, judge)):
        raise SUTConfigError("evaluator config requires comparison, answer and judge")
    _only(comparison, {"profile_id", "top_ns", "retrieval_input", "context_tokenizer"}, "comparison")
    _only(answer, {"model"}, "answer")
    _only(judge, {"model"}, "judge")
    raw_top_ns = comparison["top_ns"]
    if not isinstance(raw_top_ns, list) or any(
        type(item) is not int for item in raw_top_ns
    ):
        raise SUTConfigError("top_ns must be a list of integers")
    top_ns = tuple(raw_top_ns)
    if top_ns != COMPARISON_TOP_NS:
        raise SUTConfigError("top_ns must be exactly 100")
    if comparison.get("retrieval_input") != "question_only":
        raise SUTConfigError("comparison retrieval_input must be question_only")
    if comparison.get("context_tokenizer") != "tiktoken:0.12.0:cl100k_base":
        raise SUTConfigError("comparison tokenizer is frozen to tiktoken cl100k_base")
    return EvaluatorComparisonConfig(
        profile_id=str(comparison["profile_id"]),
        top_ns=top_ns,
        retrieval_input="question_only",
        context_tokenizer="tiktoken:0.12.0:cl100k_base",
        answer_model=str(answer["model"]),
        judge_model=str(judge["model"]),
    )


__all__ = [
    "EvaluatorComparisonConfig",
    "SUTConfigError",
    "SUTRuntimeConfig",
    "load_evaluator_config",
    "load_sut_config",
]
