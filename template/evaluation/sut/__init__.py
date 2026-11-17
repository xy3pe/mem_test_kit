"""JiuwenMemory adapter, observer hooks, and memory-store inventory."""

from importlib import import_module
from typing import Any

_EXPORTS = {
    "ADAPTER_CONTRACT_VERSION": ("harness", "ADAPTER_CONTRACT_VERSION"),
    "SUTAdapter": ("harness", "SUTAdapter"),
    "SearchExecution": ("harness", "SearchExecution"),
    "PRIVATE_BOUNDARIES": ("harness", "PRIVATE_BOUNDARIES"),
    "assert_no_source": ("no_source", "assert_no_source"),
    "no_source_extraction": ("no_source", "no_source_extraction"),
    "ArtifactObserver": ("observer", "ArtifactObserver"),
    "EvaluationObserver": ("observer", "EvaluationObserver"),
    "ObservationContext": ("observer", "ObservationContext"),
    "snapshot_value": ("observer", "snapshot_value"),
}

__all__ = tuple(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
    value = getattr(import_module(f".{module_name}", __name__), attribute)
    globals()[name] = value
    return value
