"""Console method override validation and application backed by mem_eval.engine."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from mem_eval.engine.method_profile import (
    DEFAULT_ENGINE,
    ENGINES,
    PARAMETERS,
    apply_engine,
    ensure_secondary_scorer_instance,
    validate_engine,
)
from mem_eval_workbench.server.services.memory_override_tree import (
    E_PREFIX,
    FEATURES,
    FUSION_KEY,
    REFERENCE_REVISION,
    S_PREFIX,
    TREE,
    TREE_PARAMETERS,
    iter_settings,
)

_COMPONENT_PARAM = re.compile(
    r"(?:retriever\.default|fuser\.default|recaller\.(?:keyword|vector))"
    r"\.params\.([a-z][a-z0-9_]{0,63})"
)
_WIRING = frozenset(
    {
        "keyword_recaller",
        "vector_recaller",
        "graph_recaller",
        "reranker",
        "secondary_scorer",
        "query_parser",
        "selector",
        "fuser",
        "tokenizer",
        "discloser",
        "kv_store",
        "vector_store",
        "fulltext_store",
        "fusion_channel_weights",
    }
)
_SENSITIVE_TOKENS = frozenset(
    {"key", "token", "secret", "password", "path", "url", "uri", "host", "endpoint"}
)


def _validate_component_override(key: str, value: Any) -> Any:
    match = _COMPONENT_PARAM.fullmatch(key)
    if not match or match[1] in _WIRING or (set(match[1].split("_")) & _SENSITIVE_TOKENS):
        raise ValueError(f"无法通过 KV 配置该路径 {key}")
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", value):
        return value
    is_finite_num = isinstance(value, (bool, int, float)) and math.isfinite(float(value))
    if is_finite_num and abs(float(value)) < 1e16:
        return value
    raise ValueError(f"{key} 需要有限数值、布尔值或枚举名称")


def _validate_known_field(field: Mapping[str, Any], value: Any) -> Any:
    kind = field["type"]
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{field['label']} 需要布尔值")
        return value
    if kind == "enum":
        if not isinstance(value, str) or value not in field["choices"]:
            raise ValueError(f"{field['label']} 不支持此选项")
        return value
    low, high = field["min"], field["max"]
    is_int = kind == "integer"
    allowed = (int,) if is_int else (int, float)
    if isinstance(value, bool) or not isinstance(value, allowed) or not low <= value <= high:
        unit = "整数" if is_int else "数值"
        raise ValueError(f"{field['label']} 需要 {low} 至 {high} 之间的{unit}")
    return int(value) if is_int else float(value)


def validate_overrides(values: Any) -> dict[str, Any]:
    """Validate dotted memory_api override key-value pairs."""
    if not isinstance(values, dict):
        raise ValueError("自定义参数必须为键值对象")
    result: dict[str, Any] = {}
    for key, value in values.items():
        field = TREE_PARAMETERS.get(key) or PARAMETERS.get(key)
        result[key] = (
            _validate_component_override(key, value)
            if field is None
            else _validate_known_field(field, value)
        )
    low_key, high_key = f"{E_PREFIX}dedup_medium_similarity", f"{E_PREFIX}dedup_high_similarity"
    low_val = result.get(low_key, TREE_PARAMETERS[low_key]["default"])
    high_val = result.get(high_key, TREE_PARAMETERS[high_key]["default"])
    if low_val > high_val:
        raise ValueError("语义判定阈值不能高于直接去重阈值")
    return result


def active_overrides(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return only overrides whose parent gates/conditions are currently active."""
    saved = validate_overrides(config.get("overrides") or {})
    active = {key: val for key, val in saved.items() if key not in TREE_PARAMETERS}

    def visit(nodes: tuple[dict[str, Any], ...]) -> None:
        for node in nodes:
            if node["when"]:
                when_key, allowed = node["when"]
                if saved.get(when_key, TREE_PARAMETERS[when_key]["default"]) not in allowed:
                    continue
            gate = node["gate"]
            if gate:
                gate_key = gate["key"]
                if gate_key in saved:
                    active[gate_key] = saved[gate_key]
                if not saved.get(gate_key, config.get(gate_key, gate["default"])):
                    continue
            for field in node["fields"]:
                fkey = field["key"]
                if fkey in saved:
                    active[fkey] = saved[fkey]
            visit(node["children"])

    visit(TREE)
    return active


def apply_overrides(memory_api: dict[str, Any], values: dict[str, Any]) -> None:
    """Apply validated dotted overrides in-place onto a ``memory_api`` dictionary."""
    validated = validate_overrides(values)
    if any(key.startswith(S_PREFIX) for key in validated):
        memory_api["retriever"]["default"]["params"]["secondary_scorer"] = "default"
        ensure_secondary_scorer_instance(memory_api)
    if validated.get(FUSION_KEY) == "BM25_scored_fuser":
        memory_api["fuser"]["default"]["params"]["tokenizer"] = "default"
    for key, value in validated.items():
        node = memory_api
        parts = key.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value


__all__ = [
    "DEFAULT_ENGINE",
    "ENGINES",
    "FEATURES",
    "PARAMETERS",
    "REFERENCE_REVISION",
    "TREE",
    "TREE_PARAMETERS",
    "active_overrides",
    "apply_engine",
    "apply_overrides",
    "ensure_secondary_scorer_instance",
    "iter_settings",
    "validate_engine",
    "validate_overrides",
]
