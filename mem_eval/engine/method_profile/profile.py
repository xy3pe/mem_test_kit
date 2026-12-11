"""Canonical pure-method validation, resolution, fingerprinting, diffing, and YAML I/O."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import yaml
from yaml.tokens import AliasToken, AnchorToken, TagToken

from mem_eval.common.hashing import canonical_sha256

from . import binding as _b
from . import catalog as _c


def set_dotted(doc: dict[str, Any], path: str, value: Any) -> None:
    """Write a deep copy of ``value`` into ``doc`` along a dotted ``path``."""
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = deepcopy(value)


def flatten_leaf_map(doc: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """Flatten nested mappings into dotted paths, preserving ``TABLES`` leaves intact."""
    out: dict[str, Any] = {}
    for key, val in doc.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(val, Mapping) and path not in _b.TABLES:
            out.update(flatten_leaf_map(val, path))
        else:
            out[path] = val
    return out


def apply_layers(feature_packs: list[str], overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Layer base method defaults, selected feature packs, and sparse overrides."""
    tree = deepcopy(_c.BASE_METHOD_DEFAULTS)
    if "hybrid_recall" not in feature_packs:
        tree["globals"]["vector_enabled"] = False
    for pack_id in feature_packs:
        for key, val in _c.FEATURE_PACKS[pack_id]["patch"].items():
            set_dotted(tree, key, val)
    for key, val in overrides.items():
        set_dotted(tree, key, val)
    if tree["globals"]["schema_enabled"]:
        for ns, tgt in (("extractor", "entity_schema"), ("evolver", "schema_orchestrating")):
            key = f"{ns}.default.target"
            if key not in overrides:
                set_dotted(tree, key, tgt)
    return tree


def _validate_numeric_spec(key: str, kind: str, value: Any, spec: Mapping[str, Any]) -> None:
    low, high = spec.get("min"), spec.get("max")
    if kind == "integer":
        bad = (low is not None and value < low) or (high is not None and value > high)
        if not _b.is_strict_int(value) or bad:
            raise ValueError(f"{key} 超出整数范围")
        return
    if not _b.is_finite_number(value):
        raise ValueError(f"{key} 必须是有限数值")
    fval = float(value)
    out_of_bounds = (low is not None and fval < low) or (high is not None and fval > high)
    if out_of_bounds:
        raise ValueError(f"{key} 超出数值范围")


def _is_valid_text_spec(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 240 and "$" not in value


def _validate_spec_value(key: str, value: Any, spec: Mapping[str, Any]) -> None:
    kind = spec.get("type")
    if kind == "records":
        _b.validate_records(key, value)
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{key} 必须是布尔值")
    elif kind in ("integer", "number"):
        _validate_numeric_spec(key, kind, value, spec)
    elif kind == "enum":
        choices = spec.get("choices") or {}
        valid = set(choices.keys()) if isinstance(choices, Mapping) else set(choices)
        if not isinstance(value, str) or (valid and value not in valid):
            raise ValueError(f"{key} 必须是允许的枚举值")
    elif kind == "text" and not _is_valid_text_spec(value):
        raise ValueError(f"{key} 字符串值非法")


def _validate_override_entry(
    key: Any, value: Any, extra_specs: Mapping[str, Mapping[str, Any]] | None = None
) -> tuple[str, Any]:
    if not isinstance(key, str) or not _c.KEY_PATH_RE.fullmatch(key):
        raise ValueError(f"非法的配置参数路径: {key!r}")
    if _c.is_forbidden_override_key(key):
        raise ValueError(f"部署/模型地址/密钥字段禁止写入纯方法覆写: {key}")
    spec = (
        (extra_specs or {}).get(key)
        or _b.OPTIONAL.get(key)
        or _c.PARAMETERS.get(key)
        or _b.SPECS.get(key)
    )
    if spec is not None:
        _validate_spec_value(key, value, spec)
        return key, value
    if value is None or isinstance(value, (bool, int)):
        return key, value
    if isinstance(value, float):
        if not _b.is_finite_number(value):
            raise ValueError(f"{key} 必须是有限浮点数")
        return key, value
    if isinstance(value, str):
        if len(value) > 240 or "$" in value or any(ord(ch) < 32 for ch in value):
            raise ValueError(f"{key} 包含非法字符")
        return key, value
    raise ValueError(f"{key} 仅支持标量值（bool/int/float/str/null）")


def _resolve_feature_packs(raw_packs: Any, base_preset: str) -> list[str]:
    if raw_packs is None:
        packs = list(_c.BASE_PRESETS[base_preset]["feature_packs"])
    elif isinstance(raw_packs, list) and all(isinstance(p, str) for p in raw_packs):
        packs = list(dict.fromkeys(p.strip() for p in raw_packs if p.strip()))
    else:
        raise ValueError("feature_packs 必须是能力包 ID 列表")
    for pack_id in packs:
        if pack_id not in _c.FEATURE_PACKS:
            raise ValueError(f"未知的能力开关包: {pack_id}")
    expanded: list[str] = []
    for pack_id in packs:
        for req in _c.FEATURE_PACKS[pack_id]["requires"]:
            if req not in expanded:
                expanded.append(req)
        if pack_id not in expanded:
            expanded.append(pack_id)
    pack_set = set(expanded)
    for pack_id in expanded:
        for conflict in _c.FEATURE_PACKS[pack_id]["conflicts"]:
            if conflict in pack_set:
                lhs = _c.FEATURE_PACKS[pack_id]["label"]
                rhs = _c.FEATURE_PACKS[conflict]["label"]
                raise ValueError(f"能力包冲突：{lhs} 与 {rhs} 不能同时启用")
    return expanded


def _check_cross_field_guards(
    clean_overrides: Mapping[str, Any], flat_tmp: Mapping[str, Any]
) -> None:
    if "globals.evaluation_shards" in clean_overrides:
        _b.shard_names(clean_overrides["globals.evaluation_shards"])
    stores = ("vector_store", "fulltext_store", "graph_store", "entity_store")
    if (
        any(flat_tmp.get(f"globals.evaluation_{n}_shard_mode") for n in stores)
        and flat_tmp.get("kv_store.default.target") != "shard_routed"
    ):
        raise ValueError("启用索引分片前，键值存储组件需要选择 shard_routed")
    if flat_tmp.get("globals.memory_consolidation.enabled") and not flat_tmp.get(
        "globals.write_document"
    ):
        raise ValueError("文档存储与画像整理 · 周期画像整理需要开启 Markdown 正文存储")
    has_doc = flat_tmp.get("globals.write_document") or flat_tmp.get("globals.document_enabled")
    if flat_tmp.get("globals.privacy_enabled") and has_doc:
        raise ValueError("隐私规则 · 此版本的隐私保护与文档存储或文档模式不能同时启用")
    if flat_tmp.get("globals.evaluation_human_authenticator") and not flat_tmp.get(
        "globals.privacy_enabled"
    ):
        raise ValueError("隐私规则 · 使用本人认证前需要开启隐私保护")
    if (
        flat_tmp.get("evolver.default.params.dedup_decisions")
        and flat_tmp.get("evolver.default.target") != "dynamic"
    ):
        raise ValueError("演进器 · 自定义去重动作需要选择 dynamic 实现")
    med = flat_tmp.get("evolver.default.params.dedup_medium_similarity")
    high = flat_tmp.get("evolver.default.params.dedup_high_similarity")
    if _b.is_finite_number(med) and _b.is_finite_number(high) and float(med) > float(high):
        raise ValueError("去重语义判定阈值不能高于直接去重阈值")


def validate_canonical_method(
    raw: Mapping[str, Any], *, extra_specs: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """Validate and normalize a canonical method configuration document."""
    if not isinstance(raw, Mapping):
        raise ValueError("canonical method 配置必须是对象")
    engine = _c.validate_engine(raw.get("engine", _c.DEFAULT_ENGINE))
    access_mode = str(raw.get("access_mode") or "sdk")
    if access_mode not in ("sdk", "mcp"):
        raise ValueError("access_mode 仅支持 sdk 或 mcp")
    base_preset = str(raw.get("base_preset") or "baseline_top50").strip()
    if base_preset not in _c.BASE_PRESETS:
        raise ValueError(f"未知的基线预设: {base_preset}")
    expanded = _resolve_feature_packs(raw.get("feature_packs"), base_preset)
    raw_overrides = raw.get("overrides", {})
    if not isinstance(raw_overrides, Mapping):
        raise ValueError("overrides 必须是键值映射")
    clean_overrides: dict[str, Any] = {}
    for key, val in raw_overrides.items():
        clean_key, clean_val = _validate_override_entry(key, val, extra_specs=extra_specs)
        clean_overrides[clean_key] = clean_val
    _check_cross_field_guards(
        clean_overrides, flatten_leaf_map(apply_layers(expanded, clean_overrides))
    )
    return {
        "schema_version": _c.CANONICAL_SCHEMA_VERSION,
        "engine": engine,
        "access_mode": access_mode,
        "base_preset": base_preset,
        "feature_packs": expanded,
        "overrides": dict(sorted(clean_overrides.items())),
    }


def compute_config_fingerprint(
    engine: str, access_mode: str, resolved_tree: Mapping[str, Any]
) -> str:
    """Compute canonical SHA-256 fingerprint for a resolved pure-method tree."""
    return canonical_sha256(
        {"engine": engine, "access_mode": access_mode, "resolved": _b.method_tree(resolved_tree)}
    )


def to_sdk_canvas_projection(resolved_tree: Mapping[str, Any]) -> dict[str, Any]:
    """Project a pure method tree onto the SDK Canvas schema."""
    proj = deepcopy(_c.EXAMPLE)
    for path, val in flatten_leaf_map(resolved_tree).items():
        if (path in _b.BASE or path in _b.OPTIONAL) and not _c.is_forbidden_override_key(path):
            _b.put(proj, path, val)
    if proj["globals"]["schema_enabled"]:
        proj["extractor"]["default"]["target"] = "entity_schema"
        proj["evolver"]["default"]["target"] = "schema_orchestrating"
    else:
        proj["globals"]["schema_temporal_enabled"] = False
        proj["globals"]["schema_temporal_force_enabled"] = False
        if proj["extractor"]["default"]["target"] == "entity_schema":
            proj["extractor"]["default"]["target"] = "llm"
        if proj["evolver"]["default"]["target"] == "schema_orchestrating":
            proj["evolver"]["default"]["target"] = "orchestrating_evaluation"
    return proj


def resolve_canonical_method(
    raw: Mapping[str, Any], *, extra_specs: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """Resolve canonical doc into full tree, diff-vs-base, YAML strings, and Canvas projection."""
    canonical = validate_canonical_method(raw, extra_specs=extra_specs)
    resolved_tree = apply_layers(canonical["feature_packs"], canonical["overrides"])
    preset = _c.BASE_PRESETS[canonical["base_preset"]]
    preset_tree = apply_layers(list(preset["feature_packs"]), preset["overrides"])
    flat_res, flat_pre = flatten_leaf_map(resolved_tree), flatten_leaf_map(preset_tree)
    diff_flat = {
        k: flat_res.get(k)
        for k in sorted(set(flat_res) | set(flat_pre))
        if flat_res.get(k) != flat_pre.get(k)
    }
    diff_nested: dict[str, Any] = {}
    for key, val in diff_flat.items():
        set_dotted(diff_nested, key, val)
    diff_yaml = (
        yaml.safe_dump(diff_nested, sort_keys=False, allow_unicode=True)
        if diff_nested
        else "# 与基线预设完全一致，无额外覆写\n{}\n"
    )
    return {
        "canonical": canonical,
        "resolved": resolved_tree,
        "diff_vs_base": diff_flat,
        "diff_nested": diff_nested,
        "full_yaml": yaml.safe_dump(resolved_tree, sort_keys=False, allow_unicode=True),
        "diff_yaml": diff_yaml,
        "sdk_profile": to_sdk_canvas_projection(resolved_tree),
        "config_fingerprint": compute_config_fingerprint(
            canonical["engine"], canonical["access_mode"], resolved_tree
        ),
    }


def method_fingerprint_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Return canonical resolved payload so equivalent pack/override configs share fingerprints."""
    res = resolve_canonical_method(raw)
    return {
        "engine": res["canonical"]["engine"],
        "access_mode": res["canonical"]["access_mode"],
        "resolved": _b.method_tree(res["resolved"]),
    }


def _check_yaml_node(node: Any, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("YAML 嵌套超过 32 层")
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise ValueError(f"YAML 第 {key.start_mark.line + 1} 行需要字符串键")
            if key.value in seen:
                raise ValueError(f"YAML 第 {key.start_mark.line + 1} 行存在重复键 {key.value}")
            seen.add(key.value)
            _check_yaml_node(value, depth + 1)
    elif isinstance(node, yaml.SequenceNode):
        for value in node.value:
            _check_yaml_node(value, depth + 1)


def parse_config_yaml(yaml_text: str) -> dict[str, Any]:
    """Safely parse plain YAML key-value text (forbidding anchors, aliases, and tags)."""
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise ValueError("YAML 文本不能为空")
    if len(yaml_text.encode("utf-8")) > 512 * 1024:
        raise ValueError("YAML 超过 512 KiB")
    try:
        if any(
            isinstance(tok, (AliasToken, AnchorToken, TagToken)) for tok in yaml.scan(yaml_text)
        ):
            raise ValueError("请使用普通 YAML 键值配置（不支持锚点/别名/标签）")
        _check_yaml_node(yaml.compose(yaml_text))
        doc = yaml.safe_load(yaml_text)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"YAML 解析失败: {exc}") from None
    if not isinstance(doc, dict):
        raise ValueError("YAML 根节点必须是对象映射")
    return doc


def _infer_packs_from_flat(flat_input: Mapping[str, Any]) -> list[str]:
    inferred: list[str] = []
    if flat_input.get("globals.add_infer") is True:
        inferred.append("write_infer")
    if flat_input.get("globals.vector_enabled", True) is True:
        inferred.append("hybrid_recall")
    if flat_input.get("query_parser.default.params.rewrite_enabled") is True:
        inferred.append("query_rewrite")
    if (
        flat_input.get("globals.schema_enabled") is True
        and flat_input.get("globals.schema_temporal_enabled") is True
    ):
        if "write_infer" not in inferred:
            inferred.append("write_infer")
        inferred.append("schema_temporal")
    if flat_input.get("globals.entity_enabled") is True:
        inferred.append("entity_recall")
    if flat_input.get("globals.layers_index_enabled") is True:
        inferred.append("layered_index")
    if (
        flat_input.get("globals.rerank_enabled") is True
        or flat_input.get("retriever.default.params.rerank_enabled") is True
    ):
        target = flat_input.get("reranker.default.target")
        inferred.append("api_rerank" if target == "api" else "overlap_rerank")
    return inferred


def canonical_from_full_yaml(
    yaml_text: str,
    *,
    base_preset: str = "baseline_top50",
    engine: str = _c.DEFAULT_ENGINE,
    access_mode: str = "sdk",
    extra_specs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse full method YAML back into canonical form and resolve it."""
    flat_input = flatten_leaf_map(parse_config_yaml(yaml_text))
    for key in flat_input:
        if _c.is_forbidden_override_key(key):
            raise ValueError(f"YAML 中包含部署或密钥字段（应放在模型预设/运行参数中）: {key}")
    inferred_packs = _infer_packs_from_flat(flat_input)
    flat_pack = flatten_leaf_map(apply_layers(inferred_packs, {}))
    overrides = {key: val for key, val in flat_input.items() if flat_pack.get(key) != val}
    payload = {
        "engine": engine,
        "access_mode": access_mode,
        "base_preset": base_preset,
        "feature_packs": inferred_packs,
        "overrides": overrides,
    }
    return resolve_canonical_method(payload, extra_specs=extra_specs)


@dataclass(frozen=True)
class SdkImportOptions:
    """Options controlling conversion from an SDK Canvas profile to canonical method."""

    base_preset: str = "baseline_top50"
    engine: str = _c.DEFAULT_ENGINE
    access_mode: str = "sdk"
    current_method: Mapping[str, Any] | None = None
    extra_specs: Mapping[str, Mapping[str, Any]] | None = None


_SDK_IMPORT_FIELDS = frozenset(
    {"base_preset", "engine", "access_mode", "current_method", "extra_specs"}
)


def _resolve_sdk_import_options(
    options: SdkImportOptions | None, kwargs: Mapping[str, Any]
) -> SdkImportOptions:
    unknown = set(kwargs) - _SDK_IMPORT_FIELDS
    if unknown:
        raise TypeError(f"unexpected keyword arguments: {sorted(unknown)}")
    if options is not None and kwargs:
        raise TypeError("pass either options or individual keyword arguments, not both")
    return options if options is not None else SdkImportOptions(**kwargs)


def _merge_sdk_pure_fields(
    flat_all: Mapping[str, Any], preserved_flat: Mapping[str, Any], pure_keys: set[str]
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(preserved_flat)
    for key, val in flat_all.items():
        is_placeholder = isinstance(val, str) and val.startswith("${") and val.endswith("}")
        if _c.is_forbidden_override_key(key) or key not in pure_keys or is_placeholder:
            continue
        merged[key] = val
    for absent_key in ("globals.add_infer", "classifier.default.target"):
        if absent_key in preserved_flat and absent_key not in flat_all:
            merged[absent_key] = preserved_flat[absent_key]
    clean_tree: dict[str, Any] = {}
    for key, val in merged.items():
        if not _c.is_forbidden_override_key(key):
            set_dotted(clean_tree, key, val)
    return clean_tree


def canonical_from_sdk_profile(
    sdk_profile: Mapping[str, Any], *, options: SdkImportOptions | None = None, **kwargs: Any
) -> dict[str, Any]:
    """Convert an SDK Canvas profile dict back into canonical method state."""
    opts = _resolve_sdk_import_options(options, kwargs)
    if not isinstance(sdk_profile, Mapping):
        raise ValueError("sdk_profile 必须是对象映射")
    flat_all = flatten_leaf_map(sdk_profile)
    pure_keys = set(flatten_leaf_map(_c.BASE_METHOD_DEFAULTS)) | set(_b.OPTIONAL)
    if isinstance(opts.extra_specs, Mapping):
        pure_keys.update(opts.extra_specs.keys())
    preserved: dict[str, Any] = {}
    if isinstance(opts.current_method, Mapping):
        try:
            cur = resolve_canonical_method(opts.current_method, extra_specs=opts.extra_specs)
            preserved = flatten_leaf_map(cur["resolved"])
        except ValueError:
            preserved = {}
    clean_tree = _merge_sdk_pure_fields(flat_all, preserved, pure_keys)
    return canonical_from_full_yaml(
        yaml.safe_dump(clean_tree, sort_keys=True, allow_unicode=True),
        base_preset=opts.base_preset,
        engine=opts.engine,
        access_mode=opts.access_mode,
        extra_specs=opts.extra_specs,
    )


def _migrate_from_sdk_profile(
    legacy_method: Mapping[str, Any], engine: str, access_mode: str
) -> dict[str, Any]:
    packs: list[str] = ["hybrid_recall"]
    flat_sdk = flatten_leaf_map(legacy_method["sdk_profile"])
    if flat_sdk.get("globals.vector_enabled") is False:
        packs.remove("hybrid_recall")
    if legacy_method.get("infer") or flat_sdk.get("globals.schema_enabled"):
        packs.append("write_infer")
    if flat_sdk.get("query_parser.default.params.rewrite_enabled"):
        packs.append("query_rewrite")
    if flat_sdk.get("globals.schema_enabled") and flat_sdk.get("globals.schema_temporal_enabled"):
        if "write_infer" not in packs:
            packs.append("write_infer")
        packs.append("schema_temporal")
    if flat_sdk.get("globals.entity_enabled"):
        packs.append("entity_recall")
    if flat_sdk.get("globals.layers_index_enabled"):
        packs.append("layered_index")
    if flat_sdk.get("globals.rerank_enabled"):
        target = flat_sdk.get("reranker.default.target")
        packs.append("api_rerank" if target == "api" else "overlap_rerank")
    base_tree = apply_layers(packs, {})
    flat_base = {
        **dict(_b.flatten(to_sdk_canvas_projection(base_tree))),
        **flatten_leaf_map(base_tree),
    }
    overrides: dict[str, Any] = {}
    for key, val in flat_sdk.items():
        if _c.is_forbidden_override_key(key):
            continue
        if (key in flat_base or key in _b.OPTIONAL) and flat_base.get(key) != val:
            overrides[key] = val
    preset = "schema_temporal" if "schema_temporal" in packs else "baseline_top50"
    return validate_canonical_method(
        {
            "engine": engine,
            "access_mode": access_mode,
            "base_preset": preset,
            "feature_packs": packs,
            "overrides": overrides,
        }
    )


def migrate_legacy_method_to_canonical(legacy_method: Mapping[str, Any]) -> dict[str, Any]:
    """One-shot lossless upgrade from legacy method dicts to canonical schema v2."""
    if "base_preset" in legacy_method or "feature_packs" in legacy_method:
        return validate_canonical_method(legacy_method)
    engine = _c.validate_engine(legacy_method.get("engine", _c.DEFAULT_ENGINE))
    access_mode = str(legacy_method.get("access_mode") or "sdk")
    if legacy_method.get("sdk_profile"):
        return _migrate_from_sdk_profile(legacy_method, engine, access_mode)
    packs: list[str] = ["hybrid_recall"]
    overrides: dict[str, Any] = {}
    infer = bool(legacy_method.get("infer", False))
    classifier = str(legacy_method.get("classifier") or "keyword")
    if infer:
        packs.append("write_infer")
    if bool(legacy_method.get("rewrite", False)):
        packs.append("query_rewrite")
    raw_ov = dict(legacy_method.get("overrides") or {})
    if raw_ov.get("retriever.default.params.rerank_enabled") is True:
        packs.append("overlap_rerank")
    expected_classifier = "llm" if infer else "keyword"
    if classifier != expected_classifier:
        overrides["classifier.default.target"] = classifier
    for key, val in raw_ov.items():
        if not _c.is_forbidden_override_key(key):
            overrides[key] = val
    preset = "baseline_top50" if infer else "infer_false_keyword"
    return validate_canonical_method(
        {
            "engine": engine,
            "access_mode": access_mode,
            "base_preset": preset,
            "feature_packs": packs,
            "overrides": overrides,
        }
    )
