"""Single canonical pure-method configuration model for Agent Memory.

Unifies the legacy daily overrides tree and SDK YAML into one open-schema
``base_preset + feature_packs + sparse overrides`` model that contains zero
deployment/transport/secret fields and projects bidirectionally to:
  - Level 1: Feature Packs + high-frequency parameters
  - Level 2: Plugin Flow Canvas (SDK profile projection)
  - Level 3: Full YAML & Diff-vs-Base YAML
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping

import yaml
from yaml.tokens import AliasToken, AnchorToken, TagToken

from . import console_sdk_profile as sdk
from .memory_overrides import (
    DEFAULT_ENGINE,
    ENGINES,
    PARAMETERS,
    apply_engine,
    ensure_secondary_scorer_instance,
    validate_engine,
)

CANONICAL_SCHEMA_VERSION = 2

_KEY_PATH_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){0,6}$")

# Deployment / secret / transport keys that must NEVER enter pure method config.
FORBIDDEN_OVERRIDE_SUFFIXES = (
    "_base_url",
    "_api_key",
    "_ssl_verify",
    "_timeout",
    ".url",
    ".hosts",
    ".uri",
    ".index",
    ".collection",
)
FORBIDDEN_OVERRIDE_EXACT = frozenset({
    "globals.log_level",
    "globals.llm_model",
    "globals.llm_max_tokens",
    "globals.llm_temperature",
    "globals.embedder_model",
    "globals.embedder_dim",
    "globals.reranker_model",
    "globals.reranker_dialect",
})

# Base pure-method template (superset of longmemeval_0804.yml + console_sdk_profile.yml,
# strictly stripped of URLs, ports, API keys, timeouts, and index prefixes).
BASE_METHOD_DEFAULTS: dict[str, Any] = {
    "globals": {
        "add_infer": False,
        "vector_enabled": True,
        "graph_enabled": False,
        "rerank_enabled": False,
        "layers_index_enabled": False,
        "schema_enabled": False,
        "entity_enabled": False,
        "schema_temporal_enabled": False,
        "schema_temporal_force_enabled": False,
        "chunk_size": 1024,
        "max_unit_chars": 8000,
        "importance_category_prompt_enabled": False,
        "dedup_top_k": 5,
        "dedup_min_similarity": 0.5,
        "dedup_tier_filter": False,
    },
    "classifier": {
        "default": {"target": "keyword"},
    },
    "tokenizer": {
        "default": {"target": "jieba"},
    },
    "extractor": {
        "default": {
            "target": "llm",
            "params": {
                "extract_batch_size": 10,
                "extractor_min_confidence": 0.5,
                "schema_path": "/app/agent-memory/examples/entity_schema_locomo_person.json",
                "enable_schema_selection": True,
                "schema_validation_attempts": 2,
            },
        },
    },
    "evolver": {
        "default": {
            "target": "orchestrating_evaluation",
            "params": {
                "dedup_medium_similarity": 0.7,
                "dedup_high_similarity": 0.9,
            },
        },
    },
    "constructor": {
        "default": {"target": "hybrid"},
    },
    "query_parser": {
        "default": {
            "target": "simple",
            "params": {
                "rewrite_enabled": False,
                "sanitize_enabled": True,
                "sanitize_strip_code": False,
            },
        },
    },
    "recaller": {
        "vector": {
            "params": {
                "min_similarity": 0.0,
            },
        },
    },
    "fuser": {
        "default": {
            "target": "weighted_rrf",
            "params": {
                "fusion_rrf_k": 20,
                "fusion_channel_weights": {
                    "vector": 2.0,
                    "keyword": 1.0,
                },
            },
        },
    },
    "reranker": {
        "default": {"target": "overlap"},
    },
    "retriever": {
        "default": {
            "target": "pipeline",
            "params": {
                "over_fetch_factor": 4,
                "over_fetch_floor": 60,
                "recall_max": 200,
                "rerank_max": 50,
                "min_score_ratio_uncalibrated": 0.0,
                "min_results": 0,
                "rerank_enabled": False,
                "min_score": 0.0,
                "min_score_ratio": 0.0,
                "rerank_max_query_chars": 2000,
                "rerank_max_doc_chars": 4000,
                "secondary_rank_enabled": False,
            },
        },
    },
    "secondary_scorer": {
        "default": {
            "params": {
                "score_band": 0.05,
                "importance_weight": 0.5,
                "recency_weight": 0.5,
                "recency_tau_days": 30.0,
            },
        },
    },
}

FEATURE_PACKS: dict[str, dict[str, Any]] = {
    "write_infer": {
        "id": "write_infer",
        "label": "写入推理（LLM 抽取 + 去重）",
        "description": "随写入请求同步调用 LLM 抽取事实、向量去重合并并启用 LLM 记忆分类。",
        "requires": [],
        "conflicts": [],
        "patch": {
            "globals.add_infer": True,
            "classifier.default.target": "llm",
        },
    },
    "hybrid_recall": {
        "id": "hybrid_recall",
        "label": "向量 + 全文混合召回",
        "description": "启用 Milvus 向量索引与 Elasticsearch 全文索引混合检索与融合。",
        "requires": [],
        "conflicts": [],
        "patch": {
            "globals.vector_enabled": True,
        },
    },
    "query_rewrite": {
        "id": "query_rewrite",
        "label": "查询改写",
        "description": "调用 rewrite 模型将用户提问改写为更利于召回的检索文本。",
        "requires": [],
        "conflicts": [],
        "patch": {
            "query_parser.default.params.rewrite_enabled": True,
        },
    },
    "schema_temporal": {
        "id": "schema_temporal",
        "label": "实体 Schema 与时序检索",
        "description": "自动切换 entity_schema 抽取器与 schema_orchestrating 演进器，开启实体属性时序检索。",
        "requires": ["write_infer"],
        "conflicts": [],
        "patch": {
            "globals.schema_enabled": True,
            "globals.schema_temporal_enabled": True,
            "globals.schema_temporal_force_enabled": True,
            "extractor.default.target": "entity_schema",
            "evolver.default.target": "schema_orchestrating",
        },
    },
    "entity_recall": {
        "id": "entity_recall",
        "label": "实体关联召回",
        "description": "建立实体索引并在召回端启用实体关联扩展通道。",
        "requires": [],
        "conflicts": [],
        "patch": {
            "globals.entity_enabled": True,
        },
    },
    "layered_index": {
        "id": "layered_index",
        "label": "L0 / L1 分层索引",
        "description": "为摘要（L0）和要点（L1）构建独立分层全文与向量索引。",
        "requires": [],
        "conflicts": [],
        "patch": {
            "globals.layers_index_enabled": True,
        },
    },
    "api_rerank": {
        "id": "api_rerank",
        "label": "外部 API 精排",
        "description": "使用模型预设中配置的外部 Reranker API 对融合候选重新打分（与本机词重叠精排互斥）。",
        "requires": [],
        "conflicts": ["overlap_rerank"],
        "patch": {
            "globals.rerank_enabled": True,
            "reranker.default.target": "api",
            "retriever.default.params.rerank_enabled": True,
        },
    },
    "overlap_rerank": {
        "id": "overlap_rerank",
        "label": "本机词重叠精排",
        "description": "启用零外部依赖的本机 overlap 排序器，可叠加重要度与时效性次级排序。",
        "requires": [],
        "conflicts": ["api_rerank"],
        "patch": {
            "globals.rerank_enabled": True,
            "reranker.default.target": "overlap",
            "retriever.default.params.rerank_enabled": True,
        },
    },
}

BASE_PRESETS: dict[str, dict[str, Any]] = {
    "baseline_top50": {
        "id": "baseline_top50",
        "label": "默认日评基线（baseline_top50）",
        "description": "官方主干默认配置：写入推理 + 向量/全文混合召回 + 加权 RRF。",
        "default_cutoff": 50,
        "feature_packs": ["write_infer", "hybrid_recall"],
        "overrides": {},
    },
    "infer_false_keyword": {
        "id": "infer_false_keyword",
        "label": "关闭写入推理 · 关键词直写（infer_false）",
        "description": "零写入 LLM 消耗，直接原文入库并走关键词 + 向量混合召回。",
        "default_cutoff": 50,
        "feature_packs": ["hybrid_recall"],
        "overrides": {},
    },
    "schema_temporal": {
        "id": "schema_temporal",
        "label": "实体 Schema 与时序检索",
        "description": "开启实体 Schema 抽取、实体关联与时序检索分支。",
        "default_cutoff": 50,
        "feature_packs": ["write_infer", "hybrid_recall", "schema_temporal", "entity_recall"],
        "overrides": {},
    },
    "l0_l1_layered": {
        "id": "l0_l1_layered",
        "label": "L0 / L1 分层索引",
        "description": "在默认基线上开启 L0 摘要与 L1 要点分层索引。",
        "default_cutoff": 50,
        "feature_packs": ["write_infer", "hybrid_recall", "layered_index"],
        "overrides": {},
    },
    "api_rerank": {
        "id": "api_rerank",
        "label": "外部 API 精排",
        "description": "在默认基线上开启外部 API Reranker 精排。",
        "default_cutoff": 50,
        "feature_packs": ["write_infer", "hybrid_recall", "api_rerank"],
        "overrides": {},
    },
}

# High-frequency controls surfaced in Level 1 UI with pack visibility conditions.
HIGH_FREQ_PARAMS: tuple[dict[str, Any], ...] = (
    {
        "key": "fuser.default.target",
        "label": "融合算法",
        "type": "enum",
        "choices": {
            "weighted_rrf": "加权 RRF",
            "rrf": "等权 RRF",
            "score_max": "归一化最大分",
            "BM25_scored_fuser": "BM25 词法融合",
        },
        "default": "weighted_rrf",
        "requires_pack": None,
    },
    {
        "key": "fuser.default.params.fusion_rrf_k",
        "label": "RRF 平滑常数 k",
        "type": "integer",
        "min": 1,
        "max": 10000,
        "default": 20,
        "requires_pack": None,
    },
    {
        "key": "fuser.default.params.fusion_channel_weights.vector",
        "label": "向量通道权重",
        "type": "number",
        "min": 0,
        "max": 100,
        "default": 2.0,
        "requires_pack": "hybrid_recall",
    },
    {
        "key": "fuser.default.params.fusion_channel_weights.keyword",
        "label": "关键词通道权重",
        "type": "number",
        "min": 0,
        "max": 100,
        "default": 1.0,
        "requires_pack": None,
    },
    {
        "key": "evolver.default.params.dedup_medium_similarity",
        "label": "去重语义判定阈值",
        "type": "number",
        "min": 0,
        "max": 1,
        "default": 0.7,
        "requires_pack": "write_infer",
    },
    {
        "key": "evolver.default.params.dedup_high_similarity",
        "label": "直接去重阈值",
        "type": "number",
        "min": 0,
        "max": 1,
        "default": 0.9,
        "requires_pack": "write_infer",
    },
    {
        "key": "retriever.default.params.secondary_rank_enabled",
        "label": "启用重要度与时效性次级排序",
        "type": "boolean",
        "default": False,
        "requires_pack": "overlap_rerank",
    },
    {
        "key": "extractor.default.params.schema_path",
        "label": "实体 Schema 文件",
        "type": "enum",
        "choices": {
            "/app/agent-memory/examples/entity_schema_locomo_person.json": "entity_schema_locomo_person.json",
            "/app/agent-memory/examples/entity_schema_mab.json": "entity_schema_mab.json",
        },
        "default": "/app/agent-memory/examples/entity_schema_locomo_person.json",
        "requires_pack": "schema_temporal",
    },
)


def _set_dotted(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = deepcopy(value)


def _flatten_leaf_map(doc: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in doc.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(val, Mapping) and path not in sdk.canvas_features.TABLES:
            out.update(_flatten_leaf_map(val, path))
        else:
            out[path] = val
    return out


def _is_forbidden_override_key(key: str) -> bool:
    if key in FORBIDDEN_OVERRIDE_EXACT:
        return True
    return any(key.endswith(suffix) for suffix in FORBIDDEN_OVERRIDE_SUFFIXES)


def _validate_override_entry(key: Any, value: Any, extra_specs: Mapping[str, Mapping[str, Any]] | None = None) -> tuple[str, Any]:
    if not isinstance(key, str) or not _KEY_PATH_RE.fullmatch(key):
        raise ValueError(f"非法的配置参数路径: {key!r}")
    if _is_forbidden_override_key(key):
        raise ValueError(f"部署/模型地址/密钥字段禁止写入纯方法覆写: {key}")
    # Check against dynamic SUT schema (Phase 67) or bundled known parameter specs
    spec = (extra_specs or {}).get(key) or sdk.OPTIONAL.get(key) or PARAMETERS.get(key) or sdk.SPECS.get(key)
    if spec is not None:
        kind = spec.get("type")
        if kind == "records":
            sdk.canvas_features.validate_records(key, value)
        elif kind == "boolean":
            if type(value) is not bool:
                raise ValueError(f"{key} 必须是布尔值")
        elif kind == "integer":
            if type(value) is not int or (spec.get("min") is not None and value < spec["min"]) or (spec.get("max") is not None and value > spec["max"]):
                raise ValueError(f"{key} 超出整数范围")
        elif kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"{key} 必须是有限数值")
            fval = float(value)
            if (spec.get("min") is not None and fval < spec["min"]) or (spec.get("max") is not None and fval > spec["max"]):
                raise ValueError(f"{key} 超出数值范围")
        elif kind == "enum":
            choices = spec.get("choices") or {}
            valid_set = set(choices.keys()) if isinstance(choices, Mapping) else set(choices)
            if not isinstance(value, str) or (valid_set and value not in valid_set):
                raise ValueError(f"{key} 必须是允许的枚举值")
        elif kind == "text":
            if not isinstance(value, str) or len(value) > 240 or "$" in value:
                raise ValueError(f"{key} 字符串值非法")
        return key, value

    # Open-schema safety check for future mem2.0 parameters not yet in bundled catalog
    if value is None or type(value) is bool or type(value) is int:
        return key, value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{key} 必须是有限浮点数")
        return key, value
    if isinstance(value, str):
        if len(value) > 240 or any(ord(c) < 32 for c in value) or "$" in value:
            raise ValueError(f"{key} 包含非法字符")
        return key, value
    raise ValueError(f"{key} 仅支持标量值（bool/int/float/str/null）")


def validate_canonical_method(
    raw: Mapping[str, Any],
    *,
    extra_specs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("canonical method 配置必须是对象")
    engine = validate_engine(raw.get("engine", DEFAULT_ENGINE))
    access_mode = str(raw.get("access_mode") or "sdk")
    if access_mode not in ("sdk", "mcp"):
        raise ValueError("access_mode 仅支持 sdk 或 mcp")
    base_preset = str(raw.get("base_preset") or "baseline_top50").strip()
    if base_preset not in BASE_PRESETS:
        raise ValueError(f"未知的基线预设: {base_preset}")

    raw_packs = raw.get("feature_packs")
    if raw_packs is None:
        packs = list(BASE_PRESETS[base_preset]["feature_packs"])
    elif isinstance(raw_packs, list) and all(isinstance(p, str) for p in raw_packs):
        packs = list(dict.fromkeys(p.strip() for p in raw_packs if p.strip()))
    else:
        raise ValueError("feature_packs 必须是能力包 ID 列表")

    for p in packs:
        if p not in FEATURE_PACKS:
            raise ValueError(f"未知的能力开关包: {p}")
    # Auto-resolve prerequisites (e.g. schema_temporal -> write_infer) and enforce conflicts
    expanded: list[str] = []
    for p in packs:
        for req in FEATURE_PACKS[p]["requires"]:
            if req not in expanded:
                expanded.append(req)
        if p not in expanded:
            expanded.append(p)
    pack_set = set(expanded)
    for p in expanded:
        for conflict in FEATURE_PACKS[p]["conflicts"]:
            if conflict in pack_set:
                raise ValueError(f"能力包冲突：{FEATURE_PACKS[p]['label']} 与 {FEATURE_PACKS[conflict]['label']} 不能同时启用")

    raw_overrides = raw.get("overrides", {})
    if not isinstance(raw_overrides, Mapping):
        raise ValueError("overrides 必须是键值映射")
    clean_overrides: dict[str, Any] = {}
    for k, v in raw_overrides.items():
        ck, cv = _validate_override_entry(k, v, extra_specs=extra_specs)
        clean_overrides[ck] = cv

    # Cross-field dedup threshold ordering guard
    resolved_tmp = _apply_layers(expanded, clean_overrides)
    flat_tmp = _flatten_leaf_map(resolved_tmp)
    if "globals.evaluation_shards" in clean_overrides:
        sdk.canvas_features.shard_names(clean_overrides["globals.evaluation_shards"])
    if any(flat_tmp.get(f"globals.evaluation_{n}_shard_mode") for n in ("vector_store", "fulltext_store", "graph_store", "entity_store")) and flat_tmp.get("kv_store.default.target") != "shard_routed":
        raise ValueError("启用索引分片前，键值存储组件需要选择 shard_routed")
    if flat_tmp.get("globals.memory_consolidation.enabled") and not flat_tmp.get("globals.write_document"):
        raise ValueError("文档存储与画像整理 · 周期画像整理需要开启 Markdown 正文存储")
    if flat_tmp.get("globals.privacy_enabled") and (flat_tmp.get("globals.write_document") or flat_tmp.get("globals.document_enabled")):
        raise ValueError("隐私规则 · 此版本的隐私保护与文档存储或文档模式不能同时启用")
    if flat_tmp.get("globals.evaluation_human_authenticator") and not flat_tmp.get("globals.privacy_enabled"):
        raise ValueError("隐私规则 · 使用本人认证前需要开启隐私保护")
    if flat_tmp.get("evolver.default.params.dedup_decisions") and flat_tmp.get("evolver.default.target") != "dynamic":
        raise ValueError("演进器 · 自定义去重动作需要选择 dynamic 实现")
    med = flat_tmp.get("evolver.default.params.dedup_medium_similarity")
    high = flat_tmp.get("evolver.default.params.dedup_high_similarity")
    if isinstance(med, (int, float)) and isinstance(high, (int, float)) and float(med) > float(high):
        raise ValueError("去重语义判定阈值不能高于直接去重阈值")

    return {
        "schema_version": CANONICAL_SCHEMA_VERSION,
        "engine": engine,
        "access_mode": access_mode,
        "base_preset": base_preset,
        "feature_packs": expanded,
        "overrides": dict(sorted(clean_overrides.items())),
    }


def check_canvas_configuration(method, *, extra_specs=None, sut=None):
    """Validate an editable configuration before it becomes an executable saved scheme."""
    values = method["overrides"]
    fields = to_console_fields(method)
    resolved = _flatten_leaf_map(_apply_layers(method["feature_packs"], values))
    baseline = _flatten_leaf_map(BASE_METHOD_DEFAULTS)
    for key in values:
        if key not in baseline and key not in sdk.BASE and key not in sdk.OPTIONAL and key not in (extra_specs or {}):
            raise ValueError(f"{key} 未在当前版本注册，请核对组件和参数名")
    temporal = "globals.schema_temporal_enabled"
    if "engine.default.params.message_type_key" in values and not values["engine.default.params.message_type_key"].strip():
        raise ValueError("engine.default.params.message_type_key 需要非空消息类型字段名")
    if resolved.get("globals.write_document") and any(key.startswith("constructor.default.") for key in values):
        raise ValueError("constructor.default 与 globals.write_document 冲突，Markdown 正文存储使用 document 构建器")
    if resolved.get(temporal) and not resolved.get("globals.schema_enabled"):
        raise ValueError(f"{temporal} 需要先开启实体 Schema")
    if resolved.get("globals.schema_temporal_force_enabled") and not resolved.get(temporal):
        raise ValueError("globals.schema_temporal_force_enabled 需要先开启时序检索")
    for key, target in (("extractor.default.target", "entity_schema"), ("evolver.default.target", "schema_orchestrating")):
        if key in values and (values[key] == target) != bool(resolved.get("globals.schema_enabled")):
            raise ValueError(f"{key} 与 globals.schema_enabled 冲突，实体 Schema 需要 {target}")
    for key in values:
        spec = sdk.canvas_features.PARAMETERS.get(key, {})
        targets = spec.get("targets")
        target_key = key.split(".params.")[0] + ".target" if ".params." in key else spec.get("owner", "") + ".target"
        actual = resolved.get(target_key, sdk.BASE.get(target_key, sdk.OPTIONAL.get(target_key, {}).get("default")))
        if targets and actual not in targets:
            raise ValueError(f"{key} 适用于 {' / '.join(targets)}，当前组件实现为 {actual}")
        if key in ("engine.default.params.message_type_key", "engine.default.params.default_message_type",
                   "engine.default.params.default_pipeline_name") and method["engine"] != "cloud":
            raise ValueError(f"{key} 需要选择 CloudEngine")
        if key.startswith("globals.evaluation_mcp_") and method["access_mode"] != "mcp":
            raise ValueError(f"{key} 需要选择 MCP 接入")
        if key in ("globals.evaluation_temporal_include_archived", "globals.evaluation_temporal_fallback_policy",
                   "globals.evaluation_temporal_mode", "globals.evaluation_include_undated") and not resolved.get(temporal):
            raise ValueError(f"{key} 需要先开启时序检索")
        if key in ("extractor.experience.params.category_write_limit", "appraiser.experience.params.tool_call_threshold") and not resolved.get("globals.evaluation_experience_workflow"):
            raise ValueError(f"{key} 需要先启用经验流程")
        if key == "globals.evaluation_layer_annotator_threshold" and not resolved.get("evolver.default.params.layer_annotator"):
            raise ValueError(f"{key} 需要先选择分层标注器")
    snapshot = fields.get("sdk_profile")
    if snapshot:
        projected = dict(sdk.flatten(snapshot))
        for key, value in values.items():
            if key in sdk.BASE or key in sdk.OPTIONAL:
                if projected.get(key) != value:
                    raise ValueError(f"{key} 与当前 Schema 或所选组件冲突，启动快照无法保留该值")
            elif key not in PARAMETERS and key not in baseline:
                raise ValueError(f"{key} 未接入当前冻结快照，无法保存为此运行模式")
    if not values:
        return
    # Run the native instance binder for named references and compound workflows. It only builds data.
    # A clean SUT checkout supplies the workflow templates when a workbench saves a scheme.
    checks = ("_instances", "_active", "evaluation_llm_role_settings", "_shard_mode",
              "evaluation_experience_workflow", "evaluation_video_workflow", "memory_classes",
              "evaluation_retrieval_pipeline", "retrieval_pipelines", "mode_evolvers")
    if sut is None and any(key.endswith(checks) for key in values):
        base = yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/longmemeval_0804.yml").read_text())
        try:
            native = compile_canonical_to_memory_api(base["memory_api"], method, sut=sut)
            sdk.canvas_features.validate_pipeline_references(native["memory_api"], values)
        except (ValueError, FileNotFoundError) as error:
            paths = "、".join(key for key in values if key.endswith(checks))
            raise ValueError(f"{paths} · {error}") from error


def _apply_layers(feature_packs: list[str], overrides: Mapping[str, Any]) -> dict[str, Any]:
    tree = deepcopy(BASE_METHOD_DEFAULTS)
    if "hybrid_recall" not in feature_packs:
        tree["globals"]["vector_enabled"] = False
    for pack_id in feature_packs:
        for key, val in FEATURE_PACKS[pack_id]["patch"].items():
            _set_dotted(tree, key, val)
    for key, val in overrides.items():
        _set_dotted(tree, key, val)
    if tree["globals"]["schema_enabled"]:
        for namespace, target in (("extractor", "entity_schema"), ("evolver", "schema_orchestrating")):
            key = f"{namespace}.default.target"
            if key not in overrides:
                _set_dotted(tree, key, target)
    return tree


def resolve_canonical_method(
    raw: Mapping[str, Any],
    *,
    extra_specs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve canonical doc into full method tree, diff-vs-base, full/diff YAML, and Canvas projection."""
    canonical = validate_canonical_method(raw, extra_specs=extra_specs)
    resolved_tree = _apply_layers(canonical["feature_packs"], canonical["overrides"])
    preset = BASE_PRESETS[canonical["base_preset"]]
    preset_tree = _apply_layers(list(preset["feature_packs"]), preset["overrides"])

    flat_resolved = _flatten_leaf_map(resolved_tree)
    flat_preset = _flatten_leaf_map(preset_tree)
    diff_flat: dict[str, Any] = {}
    for k in sorted(set(flat_resolved) | set(flat_preset)):
        if flat_resolved.get(k) != flat_preset.get(k):
            diff_flat[k] = flat_resolved.get(k)

    diff_nested: dict[str, Any] = {}
    for k, v in diff_flat.items():
        _set_dotted(diff_nested, k, v)

    sdk_proj = to_sdk_canvas_projection(resolved_tree)
    full_yaml = yaml.safe_dump(resolved_tree, sort_keys=False, allow_unicode=True)
    diff_yaml = (
        yaml.safe_dump(diff_nested, sort_keys=False, allow_unicode=True)
        if diff_nested
        else "# 与基线预设完全一致，无额外覆写\n{}\n"
    )
    fp = hashlib.sha256(
        json.dumps(
            {
                "engine": canonical["engine"],
                "access_mode": canonical["access_mode"],
                "resolved": sdk.canvas_features.method_tree(resolved_tree),
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()

    return {
        "canonical": canonical,
        "resolved": resolved_tree,
        "diff_vs_base": diff_flat,
        "diff_nested": diff_nested,
        "full_yaml": full_yaml,
        "diff_yaml": diff_yaml,
        "sdk_profile": sdk_proj,
        "config_fingerprint": fp,
    }


def method_fingerprint_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Return canonical resolved payload so equivalent pack/override configs share identical fingerprints."""
    res = resolve_canonical_method(raw)
    return {
        "engine": res["canonical"]["engine"],
        "access_mode": res["canonical"]["access_mode"],
        "resolved": sdk.canvas_features.method_tree(res["resolved"]),
    }


def to_sdk_canvas_projection(resolved_tree: Mapping[str, Any]) -> dict[str, Any]:
    """Project pure method tree onto the SDK Canvas schema (filling placeholder transport bindings)."""
    proj = deepcopy(sdk.EXAMPLE)
    flat_resolved = _flatten_leaf_map(resolved_tree)
    for path, val in flat_resolved.items():
        if (path in sdk.BASE or path in sdk.OPTIONAL) and not _is_forbidden_override_key(path):
            sdk.put(proj, path, val)
    # Keep schema_enabled / extractor / evolver coherent for SDK validator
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


def parse_config_yaml(yaml_text: str) -> dict[str, Any]:
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise ValueError("YAML 文本不能为空")
    if len(yaml_text.encode("utf-8")) > 512 * 1024:
        raise ValueError("YAML 超过 512 KiB")
    def check(node, depth=0):
        if depth > 32:
            raise ValueError("YAML 嵌套超过 32 层")
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key, value in node.value:
                if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                    raise ValueError(f"YAML 第 {key.start_mark.line + 1} 行需要字符串键")
                if key.value in seen:
                    raise ValueError(f"YAML 第 {key.start_mark.line + 1} 行存在重复键 {key.value}")
                seen.add(key.value)
                check(value, depth + 1)
        elif isinstance(node, yaml.SequenceNode):
            for value in node.value:
                check(value, depth + 1)
    try:
        if any(isinstance(t, (AliasToken, AnchorToken, TagToken)) for t in yaml.scan(yaml_text)):
            raise ValueError("请使用普通 YAML 键值配置（不支持锚点/别名/标签）")
        check(yaml.compose(yaml_text))
        doc = yaml.safe_load(yaml_text)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"YAML 解析失败: {exc}") from None
    if not isinstance(doc, dict):
        raise ValueError("YAML 根节点必须是对象映射")
    return doc


def canonical_from_full_yaml(
    yaml_text: str,
    *,
    base_preset: str = "baseline_top50",
    engine: str = DEFAULT_ENGINE,
    access_mode: str = "sdk",
    extra_specs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse full method YAML back into canonical (base_preset + inferred feature_packs + minimal overrides)."""
    doc = parse_config_yaml(yaml_text)
    flat_input = _flatten_leaf_map(doc)
    # Reject forbidden transport/secret keys explicitly
    for k in flat_input:
        if _is_forbidden_override_key(k):
            raise ValueError(f"YAML 中包含部署或密钥字段（应放在模型预设/运行参数中）: {k}")

    # Infer active feature packs from resolved values
    inferred_packs: list[str] = []
    if flat_input.get("globals.add_infer") is True:
        inferred_packs.append("write_infer")
    if flat_input.get("globals.vector_enabled", True) is True:
        inferred_packs.append("hybrid_recall")
    if flat_input.get("query_parser.default.params.rewrite_enabled") is True:
        inferred_packs.append("query_rewrite")
    if flat_input.get("globals.schema_enabled") is True and flat_input.get("globals.schema_temporal_enabled") is True:
        if "write_infer" not in inferred_packs:
            inferred_packs.append("write_infer")
        inferred_packs.append("schema_temporal")
    if flat_input.get("globals.entity_enabled") is True:
        inferred_packs.append("entity_recall")
    if flat_input.get("globals.layers_index_enabled") is True:
        inferred_packs.append("layered_index")
    if flat_input.get("globals.rerank_enabled") is True or flat_input.get("retriever.default.params.rerank_enabled") is True:
        if flat_input.get("reranker.default.target") == "api":
            inferred_packs.append("api_rerank")
        else:
            inferred_packs.append("overlap_rerank")

    pack_tree = _apply_layers(inferred_packs, {})
    flat_pack = _flatten_leaf_map(pack_tree)
    overrides: dict[str, Any] = {}
    for k, v in flat_input.items():
        if flat_pack.get(k) != v:
            overrides[k] = v

    return resolve_canonical_method(
        {
            "engine": engine,
            "access_mode": access_mode,
            "base_preset": base_preset,
            "feature_packs": inferred_packs,
            "overrides": overrides,
        },
        extra_specs=extra_specs,
    )


def canonical_from_sdk_profile(
    sdk_profile: Mapping[str, Any],
    *,
    base_preset: str = "baseline_top50",
    engine: str = DEFAULT_ENGINE,
    access_mode: str = "sdk",
    current_method: Mapping[str, Any] | None = None,
    extra_specs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert a Level 2 SDK Canvas profile dict back into canonical method state.

    Only projects pure method keys present in BASE_METHOD_DEFAULTS / extra_specs (never
    leaking SDK infra/wiring keys such as fulltext_store.*/entity_store.*/llm.*) and
    preserves pure-method keys absent from sdk.BASE (globals.add_infer, classifier.default.target).
    """
    if not isinstance(sdk_profile, Mapping):
        raise ValueError("sdk_profile 必须是对象映射")
    flat_all = _flatten_leaf_map(sdk_profile)
    pure_keys = set(_flatten_leaf_map(BASE_METHOD_DEFAULTS)) | set(sdk.OPTIONAL)
    if isinstance(extra_specs, Mapping):
        pure_keys.update(extra_specs.keys())

    # Start from the current resolved pure-method tree so fields omitted by sdk.BASE
    # (notably globals.add_infer and classifier.default.target) are preserved intact.
    preserved_flat: dict[str, Any] = {}
    if isinstance(current_method, Mapping):
        try:
            cur_res = resolve_canonical_method(current_method, extra_specs=extra_specs)
            preserved_flat = _flatten_leaf_map(cur_res["resolved"])
        except ValueError:
            preserved_flat = {}

    merged_flat: dict[str, Any] = dict(preserved_flat)
    for k, v in flat_all.items():
        if _is_forbidden_override_key(k):
            continue
        if k not in pure_keys:
            continue
        if isinstance(v, str) and v.startswith("${") and v.endswith("}"):
            continue
        merged_flat[k] = v

    # sdk.BASE never models globals.add_infer or classifier.default.target, so keep them
    # anchored to the previous pure-method state instead of dropping write_infer.
    for canvas_absent_key in ("globals.add_infer", "classifier.default.target"):
        if canvas_absent_key in preserved_flat and canvas_absent_key not in flat_all:
            merged_flat[canvas_absent_key] = preserved_flat[canvas_absent_key]

    clean_tree: dict[str, Any] = {}
    for k, v in merged_flat.items():
        if _is_forbidden_override_key(k):
            continue
        node = clean_tree
        parts = k.split(".")
        for part in parts[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                node[part] = nxt
            node = nxt
        node[parts[-1]] = v
    return canonical_from_full_yaml(
        yaml.safe_dump(clean_tree, sort_keys=True, allow_unicode=True),
        base_preset=base_preset,
        engine=engine,
        access_mode=access_mode,
        extra_specs=extra_specs,
    )


def to_console_fields(canonical_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Translate canonical method doc into fields consumed by daily_console/build_target_entry."""
    canon = validate_canonical_method(canonical_doc)
    resolved_tree = _apply_layers(canon["feature_packs"], canon["overrides"])
    flat = _flatten_leaf_map(resolved_tree)
    # Determine whether advanced SDK features (schema_temporal, api_rerank, entity_recall, mcp) require SDK pipeline
    needs_sdk_pipeline = (
        canon["access_mode"] == "mcp"
        or flat.get("globals.schema_enabled")
        or flat.get("globals.entity_enabled")
        or (flat.get("globals.rerank_enabled") and flat.get("reranker.default.target") == "api")
    )
    known_overrides = {
        k: v
        for k, v in flat.items()
        if k in PARAMETERS and PARAMETERS[k]["default"] != v
    }
    fields: dict[str, Any] = {
        "engine": canon["engine"],
        "access_mode": canon["access_mode"],
        "infer": bool(flat.get("globals.add_infer", False)),
        "classifier": str(flat.get("classifier.default.target") or "keyword"),
        "rewrite": bool(flat.get("query_parser.default.params.rewrite_enabled", False)),
        "overrides": known_overrides,
        "canonical_profile": canon,
    }
    if needs_sdk_pipeline:
        fields["sdk_profile"] = to_sdk_canvas_projection(resolved_tree)
    return fields


def compile_canonical_to_memory_api(
    base_memory_api: Mapping[str, Any],
    canonical_doc: Mapping[str, Any],
    *,
    sut: Path | None = None,
    embedding_dimensions: int | None = None,
) -> dict[str, Any]:
    """Single canonical compiler merging resolved pure-method tree onto evaluation base memory_api."""
    res = resolve_canonical_method(canonical_doc)
    canon = res["canonical"]
    resolved = res["resolved"]
    memory = deepcopy(dict(base_memory_api))
    ensure_secondary_scorer_instance(memory)

    # Apply every leaf from the pure method tree onto memory_api (preserving base transport/stores!)
    for path, val in _flatten_leaf_map(resolved).items():
        if _is_forbidden_override_key(path):
            continue
        _set_dotted(memory, path, val)
    if (memory.get("embedder", {}).get("default", {}).get("target") == "openai" and
            base_memory_api.get("embedder", {}).get("default", {}).get("target") == "evaluation_embedding"):
        memory["embedder"]["default"]["target"] = "evaluation_embedding"
    if embedding_dimensions is not None:
        memory["globals"]["embedder_dim"] = embedding_dimensions
        for name in ("default", "schema_entities", "layers_l0", "layers_l1"):
            instance = memory.get("vector_store", {}).get(name)
            if instance is not None:
                instance.setdefault("params", {})["dim"] = embedding_dimensions
    memory["retriever"]["default"]["params"].setdefault("secondary_scorer", "default")
    constructor_params = memory["constructor"]["default"].setdefault("params", {})
    for dep, instance in sdk.EXAMPLE["constructor"]["default"]["params"].items():
        constructor_params.setdefault(dep, instance)

    # Resolve schema_path relative to SUT checkout if schema_enabled
    ext_params = memory.get("extractor", {}).get("default", {}).get("params", {})
    schema_sha256 = ""
    if memory.get("globals", {}).get("schema_enabled") and sut is not None and isinstance(ext_params, dict):
        raw_schema = str(ext_params.get("schema_path") or "")
        if raw_schema:
            schema_file = Path(sut) / "examples" / Path(raw_schema).name
            if schema_file.is_file():
                ext_params["schema_path"] = str(schema_file)
                schema_sha256 = hashlib.sha256(schema_file.read_bytes()).hexdigest()

    apply_engine(memory, canon["engine"])
    memory["engine"]["default"]["params"].update(resolved.get("engine", {}).get("default", {}).get("params", {}))
    sdk.canvas_features.bind_native(memory, base_memory_api, canon["overrides"], sut)
    out: dict[str, Any] = {"memory_api": memory, "config_fingerprint": res["config_fingerprint"]}
    if schema_sha256:
        out["entity_schema_sha256"] = schema_sha256
    return out


def migrate_legacy_method_to_canonical(legacy_method: Mapping[str, Any]) -> dict[str, Any]:
    """One-shot lossless upgrade helper from legacy {infer, classifier, rewrite, overrides, sdk_profile}."""
    if "base_preset" in legacy_method or "feature_packs" in legacy_method:
        return validate_canonical_method(legacy_method)
    engine = validate_engine(legacy_method.get("engine", DEFAULT_ENGINE))
    access_mode = str(legacy_method.get("access_mode") or "sdk")
    packs: list[str] = ["hybrid_recall"]
    overrides: dict[str, Any] = {}

    if legacy_method.get("sdk_profile"):
        flat_sdk = _flatten_leaf_map(legacy_method["sdk_profile"])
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
            packs.append("api_rerank" if flat_sdk.get("reranker.default.target") == "api" else "overlap_rerank")
        base_tree = _apply_layers(packs, {})
        flat_base = {**dict(sdk.flatten(to_sdk_canvas_projection(base_tree))), **_flatten_leaf_map(base_tree)}
        for k, v in flat_sdk.items():
            if not _is_forbidden_override_key(k) and (k in flat_base or k in sdk.OPTIONAL) and flat_base.get(k) != v:
                overrides[k] = v
        preset = "schema_temporal" if "schema_temporal" in packs else "baseline_top50"
        return validate_canonical_method({
            "engine": engine,
            "access_mode": access_mode,
            "base_preset": preset,
            "feature_packs": packs,
            "overrides": overrides,
        })

    infer = bool(legacy_method.get("infer", False))
    classifier = str(legacy_method.get("classifier") or "keyword")
    rewrite = bool(legacy_method.get("rewrite", False))
    if infer:
        packs.append("write_infer")
    if rewrite:
        packs.append("query_rewrite")
    raw_ov = dict(legacy_method.get("overrides") or {})
    if raw_ov.get("retriever.default.params.rerank_enabled") is True:
        packs.append("overlap_rerank")
    if infer and classifier != "llm":
        overrides["classifier.default.target"] = classifier
    elif not infer and classifier != "keyword":
        overrides["classifier.default.target"] = classifier
    for k, v in raw_ov.items():
        if not _is_forbidden_override_key(k):
            overrides[k] = v
    preset = "baseline_top50" if infer else "infer_false_keyword"
    return validate_canonical_method({
        "engine": engine,
        "access_mode": access_mode,
        "base_preset": preset,
        "feature_packs": packs,
        "overrides": overrides,
    })


def catalog(*, extra_schema: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return UI metadata for Level 1/2/3 progressive canonical profile editor."""
    return {
        "schema_version": CANONICAL_SCHEMA_VERSION,
        "engines": ENGINES,
        "default_engine": DEFAULT_ENGINE,
        "base_presets": list(BASE_PRESETS.values()),
        "feature_packs": list(FEATURE_PACKS.values()),
        "high_freq_params": list(HIGH_FREQ_PARAMS),
        "sdk_canvas": sdk.catalog(method=True),
        "feature_inventory": yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/console_feature_inventory.yml").read_text()),
        **(
            {"sut_schema": dict(extra_schema)}
            if isinstance(extra_schema, Mapping) and extra_schema
            else {}
        ),
    }
