"""Business model access contracts, HTTP call executors, adapters, and task protocols."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from mem_eval.model_access.common_call import (
    CallPolicy,
    ContentPolicyIncidentEvent,
    ContentPolicyRejected,
    FailureClass,
    HttpResponse,
    HttpxTransport,
    ModelCallContext,
    ModelCallError,
    ProtocolFailureEvent,
    ProviderErrorInfo,
    TransportFailure,
    bind_model_call_context,
    model_call_boundary,
)
from mem_eval.model_access.embedding_call import (
    EmbeddingCall,
    EmbeddingCallConfig,
    EmbeddingResult,
)
from mem_eval.model_access.embedding_request import EmbeddingRequest
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig
from mem_eval.model_access.llm_call import LLMCall, LLMCallConfig, LLMResult
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import (
    LLMStage,
    StagePolicy,
    bypass_cache_stages_from_env,
    cache_profile_for_stage,
    parse_cache_bypass_stages,
    parse_stage,
    resolve_stage_policy,
)
from mem_eval.model_access.task_protocol_runner import ProtocolExecution, TaskProtocolRunner
from mem_eval.model_access.task_protocols import (
    DEFAULT_PROTOCOL_BINDINGS,
    DEFAULT_TASK_PROTOCOL_RESOLVER,
    DEFAULT_TASK_PROTOCOLS,
    PromptedTaskProtocol,
    TaskProtocolRegistry,
    TaskProtocolRegistryError,
    TaskProtocolResolver,
)

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "EmbeddingAdapter": ("embedding_adapter", "EmbeddingAdapter"),
    "EmbeddingAdapterConfig": ("embedding_adapter", "EmbeddingAdapterConfig"),
}

__all__ = [
    "DEFAULT_PROTOCOL_BINDINGS",
    "DEFAULT_TASK_PROTOCOLS",
    "DEFAULT_TASK_PROTOCOL_RESOLVER",
    "CallPolicy",
    "ContentPolicyIncidentEvent",
    "ContentPolicyRejected",
    "EmbeddingAdapter",
    "EmbeddingAdapterConfig",
    "EmbeddingCall",
    "EmbeddingCallConfig",
    "EmbeddingRequest",
    "EmbeddingResult",
    "FailureClass",
    "HttpResponse",
    "HttpxTransport",
    "LLMAdapter",
    "LLMAdapterConfig",
    "LLMCall",
    "LLMCallConfig",
    "LLMRequest",
    "LLMResult",
    "LLMStage",
    "ModelCallContext",
    "ModelCallError",
    "PromptedTaskProtocol",
    "ProtocolExecution",
    "ProtocolFailureEvent",
    "ProviderErrorInfo",
    "StagePolicy",
    "TaskProtocolRegistry",
    "TaskProtocolRegistryError",
    "TaskProtocolResolver",
    "TaskProtocolRunner",
    "TransportFailure",
    "bind_model_call_context",
    "bypass_cache_stages_from_env",
    "cache_profile_for_stage",
    "model_call_boundary",
    "parse_cache_bypass_stages",
    "parse_stage",
    "resolve_stage_policy",
]


def __getattr__(name: str) -> Any:
    if name not in _LAZY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = _LAZY_EXPORTS[name]
    value = getattr(import_module(f".{module_name}", __name__), attribute)
    globals()[name] = value
    return value
