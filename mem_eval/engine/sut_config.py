"""Strict configuration for selecting one memory-system implementation."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.contracts.sut import SUTSpec

COMPARISON_TOP_NS = (100,)
_COMPARISON_RETRIEVAL_INPUT = "question_only"
_COMPARISON_TOKENIZER = "tiktoken:0.12.0:cl100k_base"


class SUTConfigError(ValueError):
    """Raised when a SUT or comparison evaluator YAML configuration is invalid."""


@dataclass(frozen=True)
class SUTRuntimeConfig:
    """Validated SUT specification paired with its HTTP runtime endpoint config."""

    spec: SUTSpec
    transport: str
    base_url: str
    token_env: str
    timeout_seconds: float

    def token(self) -> str:
        """Return the bearer token from ``token_env``, or an empty string if unset."""
        return os.getenv(self.token_env, "") if self.token_env else ""


@dataclass(frozen=True)
class EvaluatorComparisonConfig:
    """Frozen comparison evaluator parameters for cross-SUT benchmarks."""

    profile_id: str
    top_ns: tuple[int, ...]
    retrieval_input: str
    context_tokenizer: str
    answer_model: str
    judge_model: str


def _require_allowed_keys(data: Mapping[str, Any], allowed: set[str], name: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise SUTConfigError(f"{name} has unknown fields: {sorted(unknown)}")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def load_sut_config(path: str | Path) -> SUTRuntimeConfig:
    """Load and strictly validate a ``sut.<kind>.yml`` runtime configuration file."""
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise SUTConfigError("SUT config must be a mapping")
    _require_allowed_keys(payload, {"schema_version", "sut", "runtime"}, "SUT config")
    if payload.get("schema_version") != 1:
        raise SUTConfigError("SUT config schema_version must be 1")
    sut = payload.get("sut")
    runtime = payload.get("runtime")
    if not isinstance(sut, Mapping) or not isinstance(runtime, Mapping):
        raise SUTConfigError("SUT config requires sut and runtime mappings")
    _require_allowed_keys(
        sut,
        {"kind", "repository", "commit", "adapter_contract", "semantic_config_sha256"},
        "sut",
    )
    _require_allowed_keys(
        runtime,
        {"transport", "base_url", "token_env", "timeout_seconds"},
        "runtime",
    )
    if runtime.get("transport") != "http":
        raise SUTConfigError("the only production transport is mem-eval-sut-v1 HTTP")
    return SUTRuntimeConfig(
        spec=SUTSpec(
            kind=str(sut["kind"]),
            repository=str(sut["repository"]),
            commit=str(sut["commit"]),
            adapter_contract=str(sut.get("adapter_contract", "mem-eval-sut-v1")),
            semantic_config_sha256=str(sut["semantic_config_sha256"]),
        ),
        transport="http",
        base_url=str(runtime["base_url"]),
        token_env=str(runtime.get("token_env", "")),
        timeout_seconds=float(runtime["timeout_seconds"]),
    )


def _validate_comparison_section(comparison: Mapping[str, Any]) -> tuple[int, ...]:
    _require_allowed_keys(
        comparison,
        {"profile_id", "top_ns", "retrieval_input", "context_tokenizer"},
        "comparison",
    )
    raw_top_ns = comparison["top_ns"]
    if not isinstance(raw_top_ns, list) or any(not _is_strict_int(item) for item in raw_top_ns):
        raise SUTConfigError("top_ns must be a list of integers")
    top_ns = tuple(raw_top_ns)
    if top_ns != COMPARISON_TOP_NS:
        raise SUTConfigError("top_ns must be exactly 100")
    if comparison.get("retrieval_input") != _COMPARISON_RETRIEVAL_INPUT:
        raise SUTConfigError("comparison retrieval_input must be question_only")
    if comparison.get("context_tokenizer") != _COMPARISON_TOKENIZER:
        raise SUTConfigError("comparison tokenizer is frozen to tiktoken cl100k_base")
    return top_ns


def load_evaluator_config(path: str | Path) -> EvaluatorComparisonConfig:
    """Load and validate the frozen cross-SUT comparison evaluator configuration."""
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise SUTConfigError("evaluator config must be a mapping")
    _require_allowed_keys(
        payload,
        {"schema_version", "comparison", "answer", "judge"},
        "evaluator config",
    )
    if payload.get("schema_version") != 1:
        raise SUTConfigError("evaluator config schema_version must be 1")
    comparison = payload.get("comparison")
    answer = payload.get("answer")
    judge = payload.get("judge")
    if not all(isinstance(item, Mapping) for item in (comparison, answer, judge)):
        raise SUTConfigError("evaluator config requires comparison, answer and judge")
    if (
        not isinstance(comparison, Mapping)
        or not isinstance(answer, Mapping)
        or not isinstance(judge, Mapping)
    ):
        raise SUTConfigError("evaluator config requires comparison, answer and judge")
    top_ns = _validate_comparison_section(comparison)
    _require_allowed_keys(answer, {"model"}, "answer")
    _require_allowed_keys(judge, {"model"}, "judge")
    return EvaluatorComparisonConfig(
        profile_id=str(comparison["profile_id"]),
        top_ns=top_ns,
        retrieval_input=_COMPARISON_RETRIEVAL_INPUT,
        context_tokenizer=_COMPARISON_TOKENIZER,
        answer_model=str(answer["model"]),
        judge_model=str(judge["model"]),
    )


__all__ = [
    "COMPARISON_TOP_NS",
    "EvaluatorComparisonConfig",
    "SUTConfigError",
    "SUTRuntimeConfig",
    "load_evaluator_config",
    "load_sut_config",
]
