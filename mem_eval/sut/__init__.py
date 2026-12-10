"""Memory SUT adapters, evaluation harness, observer hooks, and store inventory."""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS: dict[str, tuple[str, str]] = {
    "ADAPTER_CONTRACT_VERSION": ("harness", "ADAPTER_CONTRACT_VERSION"),
    "OBSERVER_SNAPSHOT_SCHEMA_VERSION": ("observer", "OBSERVER_SNAPSHOT_SCHEMA_VERSION"),
    "PRIVATE_BOUNDARIES": ("harness", "PRIVATE_BOUNDARIES"),
    "ArtifactObserver": ("observer", "ArtifactObserver"),
    "BackendError": ("explorer_backends", "BackendError"),
    "BackendViews": ("explorer_backends", "BackendViews"),
    "EvalHarness": ("eval_harness", "EvalHarness"),
    "EvaluationObserver": ("observer", "EvaluationObserver"),
    "HTTPMemorySUT": ("http_client", "HTTPMemorySUT"),
    "McpAdapter": ("mcp_client", "McpAdapter"),
    "MemorySUT": ("protocol", "MemorySUT"),
    "MemoryStoreBackends": ("backend_clients", "MemoryStoreBackends"),
    "NativeSUTBackend": ("service_backend", "NativeSUTBackend"),
    "NativeSUTConfig": ("service_backend", "NativeSUTConfig"),
    "ObservationContext": ("observer", "ObservationContext"),
    "SUTAdapter": ("harness", "SUTAdapter"),
    "SUTHTTPError": ("http_client", "SUTHTTPError"),
    "SUTRuntimeConfigLike": ("protocol", "SUTRuntimeConfigLike"),
    "SUTSearchOptions": ("harness", "SUTSearchOptions"),
    "SearchExecution": ("harness", "SearchExecution"),
    "StageObservation": ("observer", "StageObservation"),
    "build_memory_sut": ("factory", "build_memory_sut"),
    "component_configuration": ("harness", "component_configuration"),
    "make_server": ("http_service", "make_server"),
    "measure_memory_store": ("memory_store_inventory", "measure_memory_store"),
    "method_query_extensions": ("schema_temporal", "method_query_extensions"),
    "open_memory_store_backends": ("backend_clients", "open_memory_store_backends"),
    "question_message_filter": ("message_visibility", "question_message_filter"),
    "ranked_provenance_units": ("schema_temporal", "ranked_provenance_units"),
    "snapshot_value": ("observer", "snapshot_value"),
    "temporal_extensions": ("schema_temporal", "temporal_extensions"),
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = getattr(import_module(f".{module_name}", __name__), attribute)
    globals()[name] = value
    return value
