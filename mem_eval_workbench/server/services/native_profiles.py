"""Portable native SDK YAML documents and content-addressed snapshot helpers."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from mem_eval.engine import method_profile as mp
from mem_eval.storage.profile_yaml import (
    digest,
    dump,
    freeze,
    load,
    read_snapshot,
    store,
    write_once,
)
from mem_eval_workbench.server.config import default_kit_root
from mem_eval_workbench.server.services import sdk_profile_service as sdk

_RESERVED = frozenset({"__proto__", "prototype"})
_SECRET_RE = re.compile(
    r"(?:^|_)(?:api_key|password|secret|access_token|auth_token|key_hex|key_b64)$",
    re.IGNORECASE,
)
_ENV_REF_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z_0-9]*(?::-)?\}")
_NON_SDK_SECTIONS = frozenset(
    {"memory_api", "method", "subject_id", "cutoff", "cutoffs", "daily_routine"}
)


def method_digest(doc: Mapping[str, Any]) -> str:
    """Compute a deployment-free semantic SHA-256 digest of a native SDK document."""
    deploy_keys = mp.sdk.canvas_features.DEPLOYMENT_KEYS

    def _semantic(value: Any, path: str = "") -> Any:
        if isinstance(value, list):
            return [_semantic(item, path) for item in value]
        if not isinstance(value, Mapping):
            return value
        result: dict[str, Any] = {}
        for key, item in value.items():
            child = f"{path}.{key}" if path else key
            excluded = (
                child == "globals.log_level"
                or child.endswith(mp.FORBIDDEN_OVERRIDE_SUFFIXES)
                or bool(_SECRET_RE.search(key))
                or child.removeprefix("globals.") in deploy_keys
            )
            if not excluded:
                result[key] = _semantic(item, child)
        return result

    payload = json.dumps(
        _semantic(doc),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return digest(payload)


def _check_native_tree(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or any(part in _RESERVED for part in key.split(".")):
                raise ValueError("原生配置包含非法参数名")
            is_secret = bool(_SECRET_RE.search(key))
            allowed_val = item in (None, "", "no-auth") or (
                isinstance(item, str) and bool(_ENV_REF_RE.fullmatch(item))
            )
            if is_secret and not allowed_val:
                raise ValueError(f"{key} 请使用环境变量引用")
            _check_native_tree(item)
    elif isinstance(value, list):
        for item in value:
            _check_native_tree(item)
    elif not isinstance(value, (str, bool, int, float, type(None))):
        raise ValueError("原生配置包含不支持的数据类型")


def validate(doc: Any, subject: str = "agent_memory") -> dict[str, Any]:
    """Validate structure, secret safety, and optional SDK schema for ``doc``."""
    if not isinstance(doc, dict) or not doc:
        raise ValueError("原生配置需要非空 YAML 映射")
    _check_native_tree(doc)
    if subject == "agent_memory":
        for key, section in doc.items():
            if key in _NON_SDK_SECTIONS or not isinstance(section, dict):
                raise ValueError(f"{key} 不是原生 SDK 配置段")
            if key not in {"globals", "prompts"} and any(
                not isinstance(v, (dict, str)) for v in section.values()
            ):
                raise ValueError(f"{key} 需要具名组件实例")
        _validate_with_jiuwen_sdk(doc)
    return doc


def _validate_with_jiuwen_sdk(doc: dict[str, Any]) -> None:
    try:
        from jiuwen_memory.common.errors import ValidationError
        from jiuwen_memory.config import Config
    except ImportError:
        return
    try:
        Config.from_dict(doc).context()
    except (ValueError, TypeError, ValidationError) as exc:
        raise ValueError(f"无效的原生配置：{exc}") from exc


@lru_cache(maxsize=2)
def _evaluation_defaults(kit_root: Path | None = None) -> dict[str, Any]:
    root = kit_root or default_kit_root()
    for rel in (
        "configs/suites/longmemeval_0804.yml",
        "template/evaluation/configs/longmemeval_0804.yml",
    ):
        cand = root / rel
        if cand.is_file():
            loaded = yaml.safe_load(cand.read_bytes()) or {}
            return loaded.get("memory_api", {})
    return {}


def complete_instances(doc: dict[str, Any]) -> None:
    """Replace evaluator adapter targets with portable native provider targets."""
    defaults: dict[str, Any] = {}
    try:
        from jiuwen_memory.config.defaults import default_config_dict

        defaults = default_config_dict()
    except ImportError:
        defaults = {}
    providers = {
        "llm": ("evaluation_llm", "openai"),
        "embedder": ("evaluation_embedding", "openai"),
        "evolver": ("orchestrating_evaluation", "orchestrating"),
    }
    for namespace, instances in doc.items():
        if namespace in {"globals", "prompts"} or not isinstance(instances, dict):
            continue
        for name, spec in instances.items():
            if not isinstance(spec, dict):
                continue
            if "target" not in spec:
                ref = defaults.get(namespace, {}).get(name) or {}
                spec["target"] = ref if isinstance(ref, str) else ref.get("target", name)
            if namespace in providers:
                adapter, provider = providers[namespace]
                if spec.get("target") == adapter:
                    spec["target"] = provider


def from_method(method: Mapping[str, Any], sut: Path | None = None) -> dict[str, Any]:
    """Compile a canonical method dict into a portable native SDK document."""
    legacy_sdk = method.get("sdk_profile")
    base = deepcopy(legacy_sdk or mp.EXAMPLE)
    canonical = method if "base_preset" in method else mp.migrate_legacy_method_to_canonical(method)
    evaluation = _evaluation_defaults()
    for path in canonical.get("overrides", {}):
        parts = path.split(".")
        if len(parts) < 3 or parts[0] == "globals":
            continue
        namespace, name = parts[0], parts[1]
        ref = evaluation.get(namespace, {}).get(name)
        if ref and name not in base.get(namespace, {}):
            base.setdefault(namespace, {})[name] = deepcopy(ref)
            role = ref.get("params", {}).get("llm") if isinstance(ref, dict) else None
            if role and role != "default":
                base.setdefault("llm", {}).setdefault(role, deepcopy(base["llm"]["default"]))
    try:
        doc = mp.compile_canonical_to_memory_api(base, canonical, sut=sut)["memory_api"]
    except FileNotFoundError as exc:
        fname = Path(exc.filename).name if exc.filename else "unknown"
        raise ValueError(f"被测源码缺少装配文件 {fname}") from exc
    complete_instances(doc)
    overrides = canonical.get("overrides", {})
    if not legacy_sdk and "globals.embedder_dim" not in overrides:
        doc.setdefault("globals", {})["embedder_dim"] = "${AML_EMBED_DIM:-1024}"
    for name, spec in doc.get("vector_store", {}).items():
        has_dim = isinstance(spec, dict) and "dim" in spec.get("params", {})
        if not legacy_sdk and has_dim and f"vector_store.{name}.params.dim" not in overrides:
            spec["params"]["dim"] = "${AML_EMBED_DIM:-1024}"
    return doc


def canvas_method(doc: Mapping[str, Any], access_mode: str = "sdk") -> dict[str, Any]:
    """Project a native SDK document back into canonical canvas method fields."""
    flat = mp.flatten_leaf_map(doc)
    for namespace, section in doc.items():
        if namespace in {"globals", "prompts"} or not isinstance(section, Mapping):
            continue
        for name, spec in section.items():
            if isinstance(spec, str):
                flat[f"{namespace}.{name}.target"] = spec
    if flat.get("evolver.default.target") == "orchestrating":
        flat["evolver.default.target"] = "orchestrating_evaluation"
    engine = str(flat.get("engine.default.target") or mp.DEFAULT_ENGINE)
    if engine not in mp.ENGINES:
        engine = mp.DEFAULT_ENGINE
    allowed = (
        set(mp.flatten_leaf_map(mp.BASE_METHOD_DEFAULTS))
        | set(mp.OPTIONAL.keys())
        | set(mp.PARAMETERS.keys())
    )
    allowed.update(k for k in mp.BASE if k.endswith(".target") and k != "llm.default.target")
    tree: dict[str, Any] = {}
    for key, value in flat.items():
        if key not in allowed or mp.is_forbidden_override_key(key):
            continue
        mp.put(tree, key, value)
    return mp.canonical_from_full_yaml(
        dump(tree),
        engine=engine,
        access_mode=access_mode,
    )["canonical"]


def _patch_native(
    current: Any,
    left: Any,
    right: Any,
    path: tuple[str, ...] = (),
) -> Any:
    if left == right:
        return current
    if left is None and isinstance(right, dict) and isinstance(current, dict):
        left = {}
    if not all(isinstance(val, dict) for val in (current, left, right)):
        return deepcopy(right)
    for key in set(left) - set(right):
        current.pop(key, None)
    for key, value in right.items():
        if key not in left or value != left[key]:
            current[key] = _patch_native(current.get(key), left.get(key), value, (*path, key))
    store_targets = mp.sdk.canvas_features.STORE_PARAM_TARGETS
    if len(path) == 2 and path[0] in store_targets and left.get("target") != right.get("target"):
        current["params"] = {**deepcopy(right.get("params", {})), **current.get("params", {})}
        mp.sdk.canvas_features.prune_storage_params(path[0], current)
    return current


def with_canvas_changes(
    doc: Mapping[str, Any],
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    sut: Path | None = None,
) -> dict[str, Any]:
    """Apply incremental canvas diff onto an existing native SDK document."""
    if before == after:
        return deepcopy(dict(doc))
    old = from_method(before, sut)
    new = from_method(after, sut)
    return _patch_native(deepcopy(dict(doc)), old, new)


bind_evaluation_stage_llms = sdk.bind_evaluation_stage_llms
validate_evaluation_memory_bindings = sdk.validate_evaluation_memory_bindings

__all__ = [
    "bind_evaluation_stage_llms",
    "canvas_method",
    "complete_instances",
    "digest",
    "dump",
    "freeze",
    "from_method",
    "load",
    "method_digest",
    "read_snapshot",
    "store",
    "validate",
    "validate_evaluation_memory_bindings",
    "with_canvas_changes",
    "write_once",
]
