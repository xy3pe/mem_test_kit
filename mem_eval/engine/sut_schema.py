"""Zero-execution static declarative SUT configuration schema loader.

Reads an optional CI-generated ``config_schema.json`` (or ``docs/config_schema.json``)
from an Agent Memory checkout using pure ``json.loads`` — NEVER importing or executing
code from untrusted Fork/MR checkouts — and falls back cleanly to the bundled schema
when older commits do not ship a static schema file.
"""

from __future__ import annotations

import ast
import json
import math
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.engine.method_profile import (
    ENGINES,
    OPTIONAL,
    PARAMETERS,
    SCHEMAS,
    SPECS,
    TARGETS,
    is_forbidden_override_key,
)

REFERENCE_REVISION = "fb3170e0a113d6c067e53ec0b37357e0f97b1b68"

_KEY_PATH_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){0,6}$")
_VALID_PARAM_TYPES = frozenset({"boolean", "integer", "number", "enum", "text"})
_MAX_SCHEMA_BYTES = 512 * 1024
_SCHEMA_CANDIDATES = ("config_schema.json", "docs/config_schema.json")
_CONFIG_READER_TARGETS = frozenset(
    {
        "config",
        "config.params",
        "config.ctx.globals",
        "ctx.globals",
        "globals_config",
    }
)


def _extract_call_key(call: ast.Call) -> str | None:
    if not isinstance(call.func, ast.Attribute):
        return None
    fn = call.func
    if fn.attr == "cfg_get":
        offset = 1
    elif fn.attr == "get" and ast.unparse(fn.value) in _CONFIG_READER_TARGETS:
        offset = 0
    else:
        return None
    if len(call.args) <= offset:
        return None
    key = call.args[offset]
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value
    return None


@lru_cache(maxsize=2)
def source_parameter_reads(sut: str | Path, revision: str) -> dict[str, Any]:
    """Index literal config reads in the selected immutable SUT without importing plugins."""
    root = Path(sut)
    if not (root / "jiuwen_memory").is_dir():
        raise ValueError("当前执行环境缺少 Agent Memory 源码目录")
    readers: dict[str, set[str]] = {}
    for source in sorted((root / "jiuwen_memory").rglob("*.py")):
        if source.is_symlink():
            continue
        module = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(module):
            if not isinstance(node, ast.Call):
                continue
            key_name = _extract_call_key(node)
            if key_name is not None:
                readers.setdefault(key_name, set()).add(f"{source.relative_to(root)}:{node.lineno}")
    return {
        "revision": revision,
        "parameters": {key: sorted(values) for key, values in sorted(readers.items())},
    }


def _bundled_parameters() -> dict[str, dict[str, Any]]:
    params: dict[str, dict[str, Any]] = {}
    for key, spec in (PARAMETERS | OPTIONAL).items():
        if not is_forbidden_override_key(key):
            params[key] = dict(spec)
    for key, spec in SPECS.items():
        if key not in params and not is_forbidden_override_key(key):
            params[key] = dict(spec)
    return params


def _is_finite_bound(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def _sanitize_external_param(key: Any, raw_spec: Any) -> dict[str, Any] | None:
    if not isinstance(key, str) or not _KEY_PATH_RE.fullmatch(key):
        return None
    if is_forbidden_override_key(key) or not isinstance(raw_spec, Mapping):
        return None
    kind = str(raw_spec.get("type") or "").strip()
    if kind not in _VALID_PARAM_TYPES:
        return None
    entry: dict[str, Any] = {
        "key": key,
        "type": kind,
        "label": str(raw_spec.get("label") or key)[:120],
        "help": str(raw_spec.get("help") or "")[:300],
    }
    if "default" in raw_spec:
        entry["default"] = raw_spec["default"]
    for bound_key in ("min", "max"):
        bval = raw_spec.get(bound_key)
        if _is_finite_bound(bval):
            entry[bound_key] = bval
    if kind == "enum":
        raw_choices = raw_spec.get("choices")
        if isinstance(raw_choices, Mapping):
            entry["choices"] = {
                str(ck): str(cv) for ck, cv in raw_choices.items() if isinstance(ck, str)
            }
        elif isinstance(raw_choices, list):
            entry["choices"] = {str(c): str(c) for c in raw_choices if isinstance(c, str)}
        else:
            return None
    return entry


def _merge_external_parameters(
    bundled_params: Mapping[str, dict[str, Any]],
    raw_params: Any,
) -> tuple[dict[str, dict[str, Any]], int]:
    merged = dict(bundled_params)
    extra_count = 0
    if not isinstance(raw_params, Mapping):
        return merged, extra_count
    for key, spec in raw_params.items():
        clean = _sanitize_external_param(key, spec)
        if clean is None:
            continue
        if key not in bundled_params:
            extra_count += 1
        merged[key] = clean
    return merged, extra_count


def _merge_external_targets(raw_targets: Any) -> dict[str, list[str]]:
    merged = {key: list(values) for key, values in TARGETS.items()}
    if not isinstance(raw_targets, Mapping):
        return merged
    for comp, impls in raw_targets.items():
        valid_comp = isinstance(comp, str) and bool(re.fullmatch(r"[a-z][a-z0-9_]{0,40}", comp))
        if not valid_comp or not isinstance(impls, list):
            continue
        valid_impls = [
            item
            for item in impls
            if isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", item)
        ]
        if valid_impls:
            merged[comp] = list(dict.fromkeys([*merged.get(comp, []), *valid_impls]))
    return merged


def _merge_external_schema_files(raw_files: Any) -> list[str]:
    schema_files = list(SCHEMAS)
    if not isinstance(raw_files, list):
        return schema_files
    for item in raw_files:
        valid_name = isinstance(item, str) and bool(
            re.fullmatch(r"[A-Za-z0-9_.-]{1,100}\.json", item)
        )
        if valid_name and item not in schema_files:
            schema_files.append(item)
    return schema_files


def load_sut_schema(sut_path: str | Path | None) -> dict[str, Any]:
    """Load static declarative SUT config schema with safe fallback to bundled metadata."""
    bundled_params = _bundled_parameters()
    fallback_doc: dict[str, Any] = {
        "source": "bundled_fallback",
        "schema_version": 1,
        "reference_revision": REFERENCE_REVISION,
        "sut_path": str(sut_path or ""),
        "schema_file": "",
        "fallback_reason": "",
        "engines": dict(ENGINES),
        "targets": {key: list(values) for key, values in TARGETS.items()},
        "schema_files": list(SCHEMAS),
        "parameters": bundled_params,
        "parameter_count": len(bundled_params),
        "extra_parameter_count": 0,
    }
    if not sut_path:
        fallback_doc["fallback_reason"] = "未提供 SUT 路径"
        return fallback_doc

    sut_root = Path(sut_path)
    candidate = next(
        (sut_root / rel for rel in _SCHEMA_CANDIDATES if (sut_root / rel).is_file()), None
    )
    if candidate is None:
        fallback_doc["fallback_reason"] = "被测仓未包含静态 config_schema.json，已回退内置 Schema"
        return fallback_doc

    try:
        raw_bytes = candidate.read_bytes()
        if len(raw_bytes) > _MAX_SCHEMA_BYTES:
            raise ValueError("config_schema.json 超出 512 KiB 上限")
        raw_doc = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(raw_doc, Mapping):
            raise ValueError("config_schema.json 根节点必须是 JSON 对象")
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        fallback_doc["fallback_reason"] = (
            f"静态 config_schema.json 读取失败（{exc}），已回退内置 Schema"
        )
        return fallback_doc

    merged_params, extra_count = _merge_external_parameters(
        bundled_params, raw_doc.get("parameters")
    )
    return {
        "source": "sut_file",
        "schema_version": int(raw_doc.get("schema_version") or 1),
        "reference_revision": str(raw_doc.get("revision") or REFERENCE_REVISION),
        "sut_path": str(sut_root),
        "schema_file": str(candidate.relative_to(sut_root)),
        "fallback_reason": "",
        "engines": dict(ENGINES),
        "targets": _merge_external_targets(raw_doc.get("targets")),
        "schema_files": _merge_external_schema_files(raw_doc.get("schema_files")),
        "parameters": merged_params,
        "parameter_count": len(merged_params),
        "extra_parameter_count": extra_count,
    }
