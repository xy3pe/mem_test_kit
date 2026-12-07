"""Zero-execution static declarative SUT configuration schema loader.

Reads an optional CI-generated ``config_schema.json`` (or ``docs/config_schema.json``)
from an Agent Memory checkout using pure ``json.loads`` — NEVER importing or executing
code from untrusted Fork/MR checkouts — and falls back cleanly to the bundled schema
when older commits do not ship a static schema file.
"""

from __future__ import annotations

import ast
import json
from functools import lru_cache
import math
from pathlib import Path
import re
from typing import Any, Mapping

from . import canonical_method_profile as cmp_mod
from . import console_sdk_profile as sdk
from .memory_overrides import ENGINES, PARAMETERS

REFERENCE_REVISION = "fb3170e0a113d6c067e53ec0b37357e0f97b1b68"

_KEY_PATH_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){0,6}$")
_VALID_PARAM_TYPES = frozenset({"boolean", "integer", "number", "enum", "text"})
_MAX_SCHEMA_BYTES = 512 * 1024
_SCHEMA_CANDIDATES = ("config_schema.json", "docs/config_schema.json")


@lru_cache(maxsize=2)
def source_parameter_reads(sut, revision):
    """Index literal reads in the selected immutable SUT without importing its plugins."""
    root = Path(sut)
    if not (root / "jiuwen_memory").is_dir():
        raise ValueError("当前执行环境缺少 Agent Memory 源码目录")
    readers = {}
    for source in sorted((root / "jiuwen_memory").rglob("*.py")):
        if source.is_symlink():
            continue
        module = ast.parse(source.read_text(encoding="utf-8"))
        for call in ast.walk(module):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            fn = call.func
            if fn.attr == "cfg_get":
                offset = 1
            elif fn.attr == "get" and ast.unparse(fn.value) in {
                "config", "config.params", "config.ctx.globals", "ctx.globals", "globals_config",
            }:
                offset = 0
            else:
                continue
            if len(call.args) <= offset:
                continue
            key = call.args[offset]
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                readers.setdefault(key.value, set()).add(f"{source.relative_to(root)}:{call.lineno}")
    return {"revision": revision, "parameters": {key: sorted(values) for key, values in sorted(readers.items())}}


def _bundled_parameters() -> dict[str, dict[str, Any]]:
    params: dict[str, dict[str, Any]] = {}
    for k, spec in (PARAMETERS | sdk.OPTIONAL).items():
        if not cmp_mod._is_forbidden_override_key(k):
            params[k] = dict(spec)
    for k, spec in sdk.SPECS.items():
        if k not in params and not cmp_mod._is_forbidden_override_key(k):
            params[k] = dict(spec)
    return params


def _sanitize_external_param(key: Any, raw_spec: Any) -> dict[str, Any] | None:
    if not isinstance(key, str) or not _KEY_PATH_RE.fullmatch(key):
        return None
    if cmp_mod._is_forbidden_override_key(key):
        return None
    if not isinstance(raw_spec, Mapping):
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
        if bval is not None and not isinstance(bval, bool) and isinstance(bval, (int, float)) and math.isfinite(float(bval)):
            entry[bound_key] = bval
    raw_choices = raw_spec.get("choices")
    if kind == "enum":
        if isinstance(raw_choices, Mapping):
            entry["choices"] = {str(ck): str(cv) for ck, cv in raw_choices.items() if isinstance(ck, str)}
        elif isinstance(raw_choices, list):
            entry["choices"] = {str(c): str(c) for c in raw_choices if isinstance(c, str)}
        else:
            return None
    return entry


def load_sut_schema(sut_path: str | Path | None) -> dict[str, Any]:
    """Load static declarative SUT config schema with safe fallback to bundled metadata."""
    bundled_params = _bundled_parameters()
    fallback_doc = {
        "source": "bundled_fallback",
        "schema_version": 1,
        "reference_revision": REFERENCE_REVISION,
        "sut_path": str(sut_path or ""),
        "schema_file": "",
        "fallback_reason": "",
        "engines": dict(ENGINES),
        "targets": {k: list(v) for k, v in sdk.TARGETS.items()},
        "schema_files": list(sdk.SCHEMAS),
        "parameters": bundled_params,
        "parameter_count": len(bundled_params),
        "extra_parameter_count": 0,
    }
    if not sut_path:
        fallback_doc["fallback_reason"] = "未提供 SUT 路径"
        return fallback_doc

    sut_root = Path(sut_path)
    candidate = next((sut_root / rel for rel in _SCHEMA_CANDIDATES if (sut_root / rel).is_file()), None)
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
        fallback_doc["fallback_reason"] = f"静态 config_schema.json 读取失败（{exc}），已回退内置 Schema"
        return fallback_doc

    merged_params = dict(bundled_params)
    extra_count = 0
    raw_params = raw_doc.get("parameters")
    if isinstance(raw_params, Mapping):
        for k, spec in raw_params.items():
            clean = _sanitize_external_param(k, spec)
            if clean is None:
                continue
            if k not in bundled_params:
                extra_count += 1
            merged_params[k] = clean

    merged_targets = {k: list(v) for k, v in sdk.TARGETS.items()}
    raw_targets = raw_doc.get("targets")
    if isinstance(raw_targets, Mapping):
        for comp, impls in raw_targets.items():
            if isinstance(comp, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", comp) and isinstance(impls, list):
                valid_impls = [x for x in impls if isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", x)]
                if valid_impls:
                    merged_targets[comp] = list(dict.fromkeys([*merged_targets.get(comp, []), *valid_impls]))

    schema_files = list(sdk.SCHEMAS)
    raw_sf = raw_doc.get("schema_files")
    if isinstance(raw_sf, list):
        for sf in raw_sf:
            if isinstance(sf, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}\.json", sf) and sf not in schema_files:
                schema_files.append(sf)

    return {
        "source": "sut_file",
        "schema_version": int(raw_doc.get("schema_version") or 1),
        "reference_revision": str(raw_doc.get("revision") or REFERENCE_REVISION),
        "sut_path": str(sut_root),
        "schema_file": str(candidate.relative_to(sut_root)),
        "fallback_reason": "",
        "engines": dict(ENGINES),
        "targets": merged_targets,
        "schema_files": schema_files,
        "parameters": merged_params,
        "parameter_count": len(merged_params),
        "extra_parameter_count": extra_count,
    }
