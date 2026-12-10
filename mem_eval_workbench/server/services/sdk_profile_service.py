"""SDK profile conversion, validation, and evaluation LLM stage binding service."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

import yaml

from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.method_profile import (
    BASE,
    EXAMPLE,
    NAMES,
    OPTIONAL,
    PORTS,
    flatten,
    put,
    sdk_catalog,
    valid_address,
    validate_sdk_profile,
)

_ENV_EXPR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_EVOLVER_STAGE_LLM_SLOTS: tuple[tuple[str, str], ...] = (
    ("extract_llm", "extract"),
    ("dedup_llm", "dedup"),
    ("classify_llm", "classify"),
)
_LLM_EXTRACTOR_TARGETS = frozenset({"llm", "entity_schema", "experience", "video"})


def catalog(*, method: bool = False) -> dict[str, Any]:
    """Return the SDK profile canvas catalog."""
    return sdk_catalog(method=method)


def validate(doc: Any) -> dict[str, Any]:
    """Validate an SDK profile document via ``mem_eval.engine.method_profile``."""
    return validate_sdk_profile(doc)


def convert(body: Mapping[str, Any]) -> dict[str, Any]:
    """Convert bidirectionally between SDK YAML text and validated profile dict."""
    if not isinstance(body, Mapping):
        raise ValueError("请求必须为对象")
    if "yaml" in body and body["yaml"] is not None:
        raw_yaml = body["yaml"]
        if not isinstance(raw_yaml, str) or len(raw_yaml) > 262144:
            raise ValueError("YAML 内容必须是有效字符串")
        try:
            loaded = yaml.safe_load(raw_yaml)
        except yaml.YAMLError as exc:
            raise ValueError(f"YAML 解析失败: {exc}") from exc
        if (
            isinstance(loaded, dict)
            and set(loaded) == {"memory_api"}
            and isinstance(loaded["memory_api"], dict)
        ):
            loaded = loaded["memory_api"]
        profile = validate_sdk_profile(loaded)
        rendered = yaml.safe_dump(profile, allow_unicode=True, sort_keys=False)
        return {"profile": profile, "yaml": rendered}
    if "profile" in body and body["profile"] is not None:
        profile = validate_sdk_profile(body["profile"])
        rendered = yaml.safe_dump(profile, allow_unicode=True, sort_keys=False)
        return {"profile": profile, "yaml": rendered}
    raise ValueError("请提供 yaml 或 profile 字段")


def digest(doc: Mapping[str, Any]) -> str:
    """Compute a stable SHA-256 digest of a validated SDK profile document."""
    return canonical_sha256(dict(doc))


def resolve_env_value(value: Any, env: Mapping[str, str], fallback: str) -> str:
    """Expand ``${VAR:-default}`` references using ``env``."""
    if not isinstance(value, str):
        return str(value) if value is not None else fallback
    text = value.strip()
    if not text:
        return fallback

    def _sub(match: re.Match[str]) -> str:
        env_val = env.get(match.group(1), "")
        return env_val if env_val else (match.group(2) or "")

    resolved = _ENV_EXPR.sub(_sub, text).strip()
    return resolved or fallback


def llm_endpoint(
    doc: Mapping[str, Any] | None,
    basic_endpoint: str,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve effective LLM endpoint from an optional SDK profile document."""
    env_map = env if env is not None else os.environ
    if not isinstance(doc, Mapping):
        return basic_endpoint
    raw = (doc.get("globals") or {}).get("llm_base_url")
    if not raw:
        return basic_endpoint
    return resolve_env_value(raw, env_map, basic_endpoint)


def _bind_evolver_stage_llms(memory: dict[str, Any], llm_ns: dict[str, Any]) -> None:
    for spec in (memory.get("evolver") or {}).values():
        if not isinstance(spec, dict):
            continue
        target = spec.get("target")
        params = spec.setdefault("params", {})
        if target == "orchestrating_evaluation":
            for param_key, role in _EVOLVER_STAGE_LLM_SLOTS:
                if not params.get(param_key):
                    params[param_key] = role if role in llm_ns else "default"
        elif target in {"schema_orchestrating", "dynamic"} and not params.get("llm"):
            params["llm"] = "default"


def bind_evaluation_stage_llms(memory: dict[str, Any]) -> None:
    """Bind missing stage LLM references onto configured evaluation LLM instances."""
    if not isinstance(memory, dict):
        return
    llm_ns = memory.get("llm") if isinstance(memory.get("llm"), dict) else {}
    _bind_evolver_stage_llms(memory, llm_ns)
    for spec in (memory.get("extractor") or {}).values():
        if isinstance(spec, dict) and spec.get("target") in _LLM_EXTRACTOR_TARGETS:
            params = spec.setdefault("params", {})
            if not params.get("llm"):
                params["llm"] = "extract" if "extract" in llm_ns else "default"
    for ns in ("abstractor", "associator", "classifier"):
        for spec in (memory.get(ns) or {}).values():
            if isinstance(spec, dict) and spec.get("target") == "llm":
                params = spec.setdefault("params", {})
                if not params.get("llm"):
                    params["llm"] = "default"
    for spec in (memory.get("query_parser") or {}).values():
        if not isinstance(spec, dict):
            continue
        params = spec.setdefault("params", {})
        rewrite = params.get("rewrite_enabled")
        is_rewrite = rewrite is True or str(rewrite).strip().lower() == "true"
        if is_rewrite and not params.get("llm"):
            params["llm"] = "rewrite" if "rewrite" in llm_ns else "default"


def _check_llm_ref(
    llm_ns: Mapping[str, Any],
    owner: str,
    field: str,
    ref: Any,
) -> None:
    if ref is None or ref == "":
        raise ValueError(f"评测配置校验失败：{owner}.params.{field} 未绑定 LLM 实例")
    if isinstance(ref, str):
        if ref == "echo":
            raise ValueError(f"评测配置校验失败：{owner}.params.{field} 绑定了占位实现 'echo'")
        if ref not in llm_ns:
            raise ValueError(
                f"评测配置校验失败：{owner}.params.{field} 引用了未装配的 LLM 实例 {ref!r}"
            )
        spec = llm_ns[ref]
        target_name = (
            spec
            if isinstance(spec, str)
            else (spec.get("target") if isinstance(spec, Mapping) else None)
        )
        if target_name == "echo":
            raise ValueError(f"评测配置校验失败：{owner}.params.{field} 指向占位实现 'echo'")
    elif isinstance(ref, Mapping) and (not ref.get("target") or ref.get("target") == "echo"):
        raise ValueError(f"评测配置校验失败：{owner}.params.{field} 内联 LLM 无效")


def _validate_evolver_bindings(memory: Mapping[str, Any], llm_ns: Mapping[str, Any]) -> None:
    for name, spec in (memory.get("evolver") or {}).items():
        if not isinstance(spec, Mapping):
            continue
        params = spec.get("params") if isinstance(spec.get("params"), Mapping) else {}
        if spec.get("target") == "orchestrating_evaluation":
            for param_key, _ in _EVOLVER_STAGE_LLM_SLOTS:
                _check_llm_ref(llm_ns, f"evolver.{name}", param_key, params.get(param_key))
        elif spec.get("target") in {"schema_orchestrating", "dynamic"}:
            _check_llm_ref(llm_ns, f"evolver.{name}", "llm", params.get("llm"))


def _validate_component_bindings(memory: Mapping[str, Any], llm_ns: Mapping[str, Any]) -> None:
    for name, spec in (memory.get("extractor") or {}).items():
        if isinstance(spec, Mapping) and spec.get("target") in _LLM_EXTRACTOR_TARGETS:
            params = spec.get("params") if isinstance(spec.get("params"), Mapping) else {}
            _check_llm_ref(llm_ns, f"extractor.{name}", "llm", params.get("llm"))
    for ns in ("abstractor", "associator", "classifier"):
        for name, spec in (memory.get(ns) or {}).items():
            if isinstance(spec, Mapping) and spec.get("target") == "llm":
                params = spec.get("params") if isinstance(spec.get("params"), Mapping) else {}
                _check_llm_ref(llm_ns, f"{ns}.{name}", "llm", params.get("llm"))


def validate_evaluation_memory_bindings(memory: Mapping[str, Any]) -> None:
    """Fail closed when any evaluation memory stage would fall back to EchoLLM."""
    if not isinstance(memory, Mapping):
        return
    llm_ns = memory.get("llm") if isinstance(memory.get("llm"), Mapping) else {}
    _validate_evolver_bindings(memory, llm_ns)
    _validate_component_bindings(memory, llm_ns)
    for name, spec in (memory.get("query_parser") or {}).items():
        if not isinstance(spec, Mapping):
            continue
        params = spec.get("params") if isinstance(spec.get("params"), Mapping) else {}
        rewrite = params.get("rewrite_enabled")
        if rewrite is True or str(rewrite).strip().lower() == "true":
            _check_llm_ref(llm_ns, f"query_parser.{name}", "llm", params.get("llm"))


__all__ = [
    "BASE",
    "EXAMPLE",
    "NAMES",
    "OPTIONAL",
    "PORTS",
    "bind_evaluation_stage_llms",
    "catalog",
    "convert",
    "digest",
    "flatten",
    "llm_endpoint",
    "put",
    "resolve_env_value",
    "valid_address",
    "validate",
    "validate_evaluation_memory_bindings",
]
