"""Canonical pure-method profile, SDK/canvas bindings, compiler, and catalog."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import binding
from .binding import (
    BASE,
    CANVAS_COMPONENTS,
    CANVAS_PARAMETERS,
    CHOICES,
    DEPLOYMENT_KEYS,
    EXAMPLE,
    NAMES,
    OPTIONAL,
    PORTS,
    SCHEMAS,
    SPECS,
    STORE_PARAM_TARGETS,
    TABLES,
    TARGETS,
    flatten,
    method_tree,
    prune_storage_params,
    put,
    sdk_catalog,
    shard_names,
    split_launch_identity,
    valid_address,
    validate_records,
    validate_sdk_profile,
)
from .builder import (
    POLICIES,
    bind_native,
    canonical_catalog,
    catalog,
    compile_canonical_to_memory_api,
    migrate_legacy_method_to_canonical,
    to_console_fields,
    to_sdk_canvas_projection,
)
from .catalog import (
    BASE_METHOD_DEFAULTS,
    BASE_PRESETS,
    CANONICAL_SCHEMA_VERSION,
    DEFAULT_ENGINE,
    ENGINES,
    FEATURE_PACKS,
    FORBIDDEN_OVERRIDE_EXACT,
    FORBIDDEN_OVERRIDE_SUFFIXES,
    HIGH_FREQ_PARAMS,
    NAMED_INSTANCES,
    PARAMETERS,
    apply_engine,
    ensure_secondary_scorer_instance,
    is_forbidden_override_key,
    load_default_suite_memory_api,
    validate_engine,
)
from .profile import (
    SdkImportOptions,
    apply_layers,
    canonical_from_full_yaml,
    canonical_from_sdk_profile,
    compute_config_fingerprint,
    flatten_leaf_map,
    method_fingerprint_payload,
    parse_config_yaml,
    resolve_canonical_method,
    validate_canonical_method,
)

_CLOUD_KEYS = frozenset(
    {
        "engine.default.params.message_type_key",
        "engine.default.params.default_message_type",
        "engine.default.params.default_pipeline_name",
    }
)
_TEMPORAL_KEYS = frozenset(
    {
        "globals.evaluation_temporal_include_archived",
        "globals.evaluation_temporal_fallback_policy",
        "globals.evaluation_temporal_mode",
        "globals.evaluation_include_undated",
    }
)
_EXP_KEYS = frozenset(
    {
        "extractor.experience.params.category_write_limit",
        "appraiser.experience.params.tool_call_threshold",
    }
)
_PIPELINE_SUFFIXES = (
    "_instances",
    "_active",
    "evaluation_llm_role_settings",
    "_shard_mode",
    "evaluation_experience_workflow",
    "evaluation_video_workflow",
    "memory_classes",
    "evaluation_retrieval_pipeline",
    "retrieval_pipelines",
    "mode_evolvers",
)


def _check_active_conflicts(memory: Mapping[str, Any], configured: Mapping[str, Any]) -> None:
    for namespace in NAMED_INSTANCES:
        active_key = f"config_source.default.params.values.{namespace}_active"
        name = configured.get(active_key, "default")
        if name == "default":
            continue
        for key, value in configured.items():
            if not key.startswith(f"{namespace}.default."):
                continue
            actual: Any = memory
            for part in key.split("."):
                actual = actual.get(part) if isinstance(actual, dict) else None
            is_eval_embed = (
                key == "embedder.default.target"
                and value == "openai"
                and actual == "evaluation_embedding"
            )
            if not is_eval_embed and actual != value:
                raise ValueError(f"{key} 与 {active_key} 指定的实例 {name} 冲突")


def _check_retrieval_pipelines(
    memory: Mapping[str, Any],
    defaults: Mapping[str, Any],
    pipelines: Mapping[str, Any],
) -> None:
    pipeline_key = "engine.default.params.retrieval_pipelines"
    for name, row in pipelines.items():
        retriever = row.get("retriever")
        missing = not retriever or (
            retriever not in memory.get("retriever", {})
            and retriever not in defaults.get("retriever", {})
        )
        if missing:
            raise ValueError(
                f"{pipeline_key}.{name}.retriever 引用了未装配的检索器 {retriever or '（空）'}"
            )
        for field in ("memory_types", "exclude_memory_types"):
            if field in row:
                bad = not row[field] or any(not s.strip() or s != s.strip() for s in row[field])
                if bad:
                    raise ValueError(f"{pipeline_key}.{name}.{field} 需要有效的记忆类型")
        if set(row.get("memory_types", [])) & set(row.get("exclude_memory_types", [])):
            raise ValueError(f"{pipeline_key}.{name} 的包含类型和排除类型重叠")


def _check_mode_evolvers(
    memory: Mapping[str, Any],
    defaults: Mapping[str, Any],
    configured: Mapping[str, Any],
) -> None:
    mode_key = "engine.default.params.mode_evolvers"
    if mode_key not in configured:
        return
    store_mgr = memory.get("store_manager", {}).get("default", {}).get("params", {})
    domains = {"default"} | set(store_mgr.get("domain_stores", {}))
    allowed_modes = TABLES[mode_key]["columns"]["mode"][1]
    for mode, row in configured[mode_key].items():
        if mode not in allowed_modes:
            raise ValueError(f"{mode_key}.{mode} 不是有效的演进模式")
        for field in ("evolver", "retriever"):
            if field == "retriever" and field not in row:
                continue
            ref = row.get(field, "")
            if ref not in memory.get(field, {}) and ref not in defaults.get(field, {}):
                raise ValueError(f"{mode_key}.{mode}.{field} 引用了未装配的实例 {ref or '（空）'}")
        if "domain_store" in row and row["domain_store"] not in domains:
            raise ValueError(
                f"{mode_key}.{mode}.domain_store 引用了未装配的存储域 {row['domain_store']}"
            )


def validate_pipeline_references(memory: dict[str, Any], configured: Mapping[str, Any]) -> None:
    """Check named pipeline, active instance, and mode-evolver references."""
    from jiuwen_memory.config.defaults import default_config_dict

    defaults = default_config_dict()
    spec = memory.get("engine", {}).get("default", {})
    engine = spec.get("params", {}) if isinstance(spec, dict) else {}
    pipelines = engine.get("retrieval_pipelines", {"default": "default"})
    if "engine.default.params.retrieval_pipelines" in configured:
        _check_retrieval_pipelines(memory, defaults, pipelines)
    requested = memory.get("globals", {}).get("evaluation_retrieval_pipeline")
    if requested and requested not in pipelines:
        raise ValueError(f"globals.evaluation_retrieval_pipeline 引用了未装配的流程 {requested}")
    _check_active_conflicts(memory, configured)
    _check_mode_evolvers(memory, defaults, configured)


def _check_override_target_guards(
    method: Mapping[str, Any], values: Mapping[str, Any], resolved: Mapping[str, Any]
) -> None:
    temporal = "globals.schema_temporal_enabled"
    for key in values:
        spec = CANVAS_PARAMETERS.get(key, {})
        targets = spec.get("targets")
        tkey = (
            key.split(".params.")[0] + ".target"
            if ".params." in key
            else spec.get("owner", "") + ".target"
        )
        actual = resolved.get(tkey, BASE.get(tkey, OPTIONAL.get(tkey, {}).get("default")))
        if targets and actual not in targets:
            raise ValueError(f"{key} 适用于 {' / '.join(targets)}，当前组件实现为 {actual}")
        if key in _CLOUD_KEYS and method["engine"] != "cloud":
            raise ValueError(f"{key} 需要选择 CloudEngine")
        if key.startswith("globals.evaluation_mcp_") and method["access_mode"] != "mcp":
            raise ValueError(f"{key} 需要选择 MCP 接入")
        if key in _TEMPORAL_KEYS and not resolved.get(temporal):
            raise ValueError(f"{key} 需要先开启时序检索")
        if key in _EXP_KEYS and not resolved.get("globals.evaluation_experience_workflow"):
            raise ValueError(f"{key} 需要先启用经验流程")
        if key == "globals.evaluation_layer_annotator_threshold" and not resolved.get(
            "evolver.default.params.layer_annotator"
        ):
            raise ValueError(f"{key} 需要先选择分层标注器")


def _check_snapshot_and_pipelines(
    method: Mapping[str, Any],
    values: Mapping[str, Any],
    snapshot: Mapping[str, Any] | None,
    baseline: Mapping[str, Any],
    sut: Path | None,
) -> None:
    if snapshot:
        projected = dict(flatten(snapshot))
        for key, value in values.items():
            if key in BASE or key in OPTIONAL:
                if projected.get(key) != value:
                    raise ValueError(f"{key} 与当前 Schema 或所选组件冲突，启动快照无法保留该值")
            elif key not in PARAMETERS and key not in baseline:
                raise ValueError(f"{key} 未接入当前冻结快照，无法保存为此运行模式")
    if values and sut is None and any(key.endswith(_PIPELINE_SUFFIXES) for key in values):
        try:
            native = compile_canonical_to_memory_api(
                load_default_suite_memory_api(), method, sut=sut
            )
            validate_pipeline_references(native["memory_api"], values)
        except (ValueError, FileNotFoundError) as error:
            paths = "、".join(key for key in values if key.endswith(_PIPELINE_SUFFIXES))
            raise ValueError(f"{paths} · {error}") from error


def check_canvas_configuration(
    method: Mapping[str, Any],
    *,
    extra_specs: Mapping[str, Mapping[str, Any]] | None = None,
    sut: Path | None = None,
) -> None:
    """Validate an editable configuration before it becomes an executable saved scheme."""
    values = method["overrides"]
    fields = to_console_fields(method)
    resolved = flatten_leaf_map(apply_layers(method["feature_packs"], values))
    baseline = flatten_leaf_map(BASE_METHOD_DEFAULTS)
    known_keys = set(baseline) | set(BASE) | set(OPTIONAL) | set(extra_specs or {})
    for key in values:
        if key not in known_keys:
            raise ValueError(f"{key} 未在当前版本注册，请核对组件和参数名")
    msg_key = "engine.default.params.message_type_key"
    if msg_key in values and not values[msg_key].strip():
        raise ValueError("engine.default.params.message_type_key 需要非空消息类型字段名")
    if resolved.get("globals.write_document") and any(
        k.startswith("constructor.default.") for k in values
    ):
        raise ValueError(
            "constructor.default 与 globals.write_document 冲突，"
            "Markdown 正文存储使用 document 构建器"
        )
    temporal = "globals.schema_temporal_enabled"
    if resolved.get(temporal) and not resolved.get("globals.schema_enabled"):
        raise ValueError(f"{temporal} 需要先开启实体 Schema")
    if resolved.get("globals.schema_temporal_force_enabled") and not resolved.get(temporal):
        raise ValueError("globals.schema_temporal_force_enabled 需要先开启时序检索")
    for key, tgt in (
        ("extractor.default.target", "entity_schema"),
        ("evolver.default.target", "schema_orchestrating"),
    ):
        if key in values and (values[key] == tgt) != bool(resolved.get("globals.schema_enabled")):
            raise ValueError(f"{key} 与 globals.schema_enabled 冲突，实体 Schema 需要 {tgt}")
    _check_override_target_guards(method, values, resolved)
    _check_snapshot_and_pipelines(method, values, fields.get("sdk_profile"), baseline, sut)


# Compatibility facade matching legacy ``canonical_method_profile.sdk`` surface.
sdk = SimpleNamespace(
    EXAMPLE=EXAMPLE,
    BASE=BASE,
    OPTIONAL=OPTIONAL,
    SPECS=SPECS,
    SCHEMAS=SCHEMAS,
    TARGETS=TARGETS,
    CHOICES=CHOICES,
    PORTS=PORTS,
    NAMES=NAMES,
    flatten=flatten,
    put=put,
    valid_address=valid_address,
    validate=validate_sdk_profile,
    catalog=sdk_catalog,
    canvas_features=SimpleNamespace(
        PARAMETERS=CANVAS_PARAMETERS,
        TABLES=TABLES,
        COMPONENTS=CANVAS_COMPONENTS,
        DEPLOYMENT_KEYS=DEPLOYMENT_KEYS,
        STORE_PARAM_TARGETS=STORE_PARAM_TARGETS,
        validate_records=validate_records,
        shard_names=shard_names,
        validate_pipeline_references=validate_pipeline_references,
        method_tree=method_tree,
        split_launch_identity=split_launch_identity,
        bind_native=bind_native,
        prune_storage_params=prune_storage_params,
        _POLICIES=POLICIES,
    ),
)

__all__ = [
    "BASE",
    "BASE_METHOD_DEFAULTS",
    "BASE_PRESETS",
    "CANONICAL_SCHEMA_VERSION",
    "DEFAULT_ENGINE",
    "ENGINES",
    "EXAMPLE",
    "FEATURE_PACKS",
    "FORBIDDEN_OVERRIDE_EXACT",
    "FORBIDDEN_OVERRIDE_SUFFIXES",
    "HIGH_FREQ_PARAMS",
    "OPTIONAL",
    "PARAMETERS",
    "SCHEMAS",
    "SPECS",
    "TABLES",
    "TARGETS",
    "SdkImportOptions",
    "apply_engine",
    "bind_native",
    "binding",
    "canonical_catalog",
    "canonical_from_full_yaml",
    "canonical_from_sdk_profile",
    "catalog",
    "check_canvas_configuration",
    "compile_canonical_to_memory_api",
    "compute_config_fingerprint",
    "ensure_secondary_scorer_instance",
    "flatten",
    "is_forbidden_override_key",
    "method_fingerprint_payload",
    "method_tree",
    "migrate_legacy_method_to_canonical",
    "parse_config_yaml",
    "put",
    "resolve_canonical_method",
    "sdk",
    "sdk_catalog",
    "shard_names",
    "split_launch_identity",
    "to_console_fields",
    "to_sdk_canvas_projection",
    "validate_canonical_method",
    "validate_engine",
    "validate_pipeline_references",
    "validate_records",
    "validate_sdk_profile",
]
