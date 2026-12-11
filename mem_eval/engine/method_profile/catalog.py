"""Static catalogs, presets, feature packs, and YAML metadata for method profiles."""

from __future__ import annotations

import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

CANONICAL_SCHEMA_VERSION = 2
REFERENCE_REVISION = "f70df2a80e16becace3ada391f69440641ee9c76"

CONFIGS_ROOT = Path(__file__).resolve().parents[3] / "configs"
PROFILES_DIR = CONFIGS_ROOT / "profiles"
SUITES_DIR = CONFIGS_ROOT / "suites"

KEY_PATH_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){0,6}$")


def load_profile_yaml(filename: str) -> dict[str, Any]:
    """Load a YAML mapping from ``configs/profiles/<filename>``."""
    raw = yaml.safe_load((PROFILES_DIR / filename).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Profile YAML root must be a mapping: {filename}")
    return raw


_ENGINE_CONFIG = load_profile_yaml("console_engines.yml")
ENGINES: dict[str, dict[str, str]] = _ENGINE_CONFIG["engines"]
DEFAULT_ENGINE: str = _ENGINE_CONFIG["default_engine"]
ENGINE_DEPENDENCIES: dict[str, str] = dict(_ENGINE_CONFIG["dependencies"])
EXAMPLE: dict[str, Any] = load_profile_yaml("console_sdk_profile.yml")
SCHEMAS: tuple[str, ...] = ("entity_schema_locomo_person.json", "entity_schema_mab.json")


def validate_engine(engine: Any) -> str:
    """Validate and return a supported Agent Memory engine identifier."""
    if not isinstance(engine, str) or engine not in ENGINES:
        raise ValueError("请选择已支持的 Agent Memory 引擎")
    return engine


def apply_engine(memory_api: dict[str, Any], engine: Any) -> None:
    """Bind the selected Agent Memory engine onto ``memory_api``."""
    memory_api.setdefault("engine", {})["default"] = {
        "target": validate_engine(engine),
        "params": dict(ENGINE_DEPENDENCIES),
    }


def ensure_secondary_scorer_instance(memory_api: dict[str, Any]) -> None:
    """Ensure ``memory_api['secondary_scorer']['default']`` is an expanded mapping."""
    scorers = memory_api.setdefault("secondary_scorer", {})
    instance = scorers.setdefault("default", {})
    if isinstance(instance, str):
        instance = {"target": instance}
        scorers["default"] = instance
    instance.setdefault("target", "default")
    instance.setdefault("params", {})


def load_feature_inventory() -> dict[str, Any]:
    """Load the static feature inventory YAML."""
    return load_profile_yaml("console_feature_inventory.yml")


def load_default_suite_memory_api() -> dict[str, Any]:
    """Load the default evaluation suite ``memory_api`` template."""
    doc = yaml.safe_load((SUITES_DIR / "longmemeval_0804.yml").read_text(encoding="utf-8"))
    return dict(doc["memory_api"])


def param_kind(default: Any, *, str_kind: str = "enum") -> str:
    """Infer parameter schema type from a default scalar value."""
    if isinstance(default, bool):
        return "boolean"
    if isinstance(default, int):
        return "integer"
    if isinstance(default, float):
        return "number"
    return str_kind


_STATIC_CATALOG_YAML = """
forbidden_suffixes:
  [_base_url, _api_key, _ssl_verify, _timeout, .url, .hosts, .uri, .index, .collection]
forbidden_exact:
  [globals.log_level, globals.llm_model, globals.llm_max_tokens, globals.llm_temperature,
   globals.embedder_model, globals.embedder_dim, globals.reranker_model, globals.reranker_dialect]
deployment_keys:
  [evaluation_mcp_transport, evaluation_mcp_auth, evaluation_kv_verify_tls,
   evaluation_vector_verify_tls]
fuser_choices:
  {weighted_rrf: 加权 RRF, rrf: 等权 RRF, score_max: 归一化最大分,
   BM25_scored_fuser: BM25 词法融合}
core_params:
  fuser.default.target: [融合算法, weighted_rrf, 选择关键词与向量候选的合并方式。]
  globals.max_unit_chars:
    [原文预切分上限, 8000, 按字符切分过长的输入单元。0 表示关闭预切分。, 0, 1000000]
  globals.chunk_size: [索引分块大小, 1024, 固定窗口分块器写入索引时使用的字符数。, 1, 65536]
  globals.importance_category_prompt_enabled:
    [重要度分类提示, false, 在 LLM 分类或事实抽取提示中加入重要度类别；关键词直写时无此模型步骤。]
  extractor.default.params.extractor_min_confidence:
    [抽取置信度下限, 0.5, 丢弃置信度低于此值的事实。, 0, 1]
  extractor.default.params.extract_batch_size:
    [单批抽取单元数, 10, 一次抽取调用容纳的原始记忆单元数。, 1, 1000]
  globals.dedup_top_k: [去重候选数, 5, 向量去重时最多取回多少个相似候选。, 1, 1000]
  globals.dedup_min_similarity: [去重召回相似度下限, 0.5, 进入向量去重候选集的最低相似度。, 0, 1]
  globals.dedup_tier_filter: [同类别去重, false, 将去重候选限制在相同记忆类别 tier 内。]
  evolver.default.params.dedup_medium_similarity:
    [语义判定阈值, 0.7, 通常低于此值时新增记忆；共享精确标识时仍可进入判定。, 0, 1]
  evolver.default.params.dedup_high_similarity:
    [直接去重阈值, 0.9, 达到此值且内容满足重复条件时跳过 LLM 判定。日评适配器默认 0.9。, 0, 1]
  query_parser.default.params.sanitize_enabled:
    [查询清洗, true, 清理包装元数据、控制字符和多余空白。]
  query_parser.default.params.sanitize_strip_code:
    [移除代码块, false, 清洗时删除整段 Markdown 围栏代码。]
  retriever.default.params.over_fetch_factor:
    [每路超采样倍数, 4, 按 Top K 的倍数扩大每路候选。, 1, 100]
  retriever.default.params.over_fetch_floor:
    [每路候选下限, 60, 与 Top K × 超采样倍数取较大值，再应用上限。, 1, 10000]
  retriever.default.params.recall_max:
    [每路候选上限, 200, 限制每路召回数量。设为 0 取消上限。, 0, 10000]
  retriever.default.params.rerank_max:
    [复核与精排预算, 50, 与 Top K 取较大值，限定融合后用于复核和精排的候选数。, 1, 10000]
  recaller.vector.params.min_similarity:
    [向量相似度下限, 0.0, 正值过滤低于阈值的命中；小于或等于 0 时关闭过滤。, -1, 1]
  fuser.default.params.fusion_rrf_k:
    [加权 RRF 平滑常数, 20, 值越大，排名相邻的候选贡献越接近。, 1, 10000]
  fuser.default.params.k:
    [等权 RRF 平滑常数, 60, 各通道使用相同权重，按倒数排名贡献得分。, 1, 10000]
  fuser.default.params.fusion_channel_weights.vector:
    [向量通道权重, 2.0, 向量命中在融合分中的权重。, 0, 100]
  fuser.default.params.fusion_channel_weights.keyword:
    [关键词通道权重, 1.0, 关键词命中在融合分中的权重。, 0, 100]
  fuser.default.params.bm25_k1: [词频饱和系数 k1, 1.2, 调节重复命中同一查询词的增益。, 0.01, 10]
  fuser.default.params.bm25_b:
    [长度归一化系数 b, 0.75, 1 表示完整应用文档长度校正，0 表示关闭。, 0, 1]
  fuser.default.params.bm25_lexical_weight:
    [词法分权重, 1.0, 候选并集的 BM25 词法轴权重。0 表示关闭此轴。, 0, 100]
  retriever.default.params.min_score_ratio_uncalibrated:
    [未精排相对阈值, 0.0, 未取得精排分数时，按最高正分的比例筛选。, 0, 1]
  retriever.default.params.min_results:
    [正分结果保底数, 0, 阈值过滤后从正分候选回填，最多回填到 Top K。, 0, 10000]
  retriever.default.params.rerank_enabled:
    [词重叠精排, false, 启用本机 overlap 排序器，按查询与候选的分词重叠打分。]
  retriever.default.params.min_score: [精排绝对阈值, 0.0, 精排成功后保留分数达到此值的候选。, 0, 1]
  retriever.default.params.min_score_ratio:
    [精排相对阈值, 0.0, 精排成功后按最高正分的比例筛选。, 0, 1]
  retriever.default.params.rerank_max_query_chars:
    [精排查询字符上限, 2000, 截取送入精排器的查询文本。, 1, 100000]
  retriever.default.params.rerank_max_doc_chars:
    [精排候选字符上限, 4000, 截取送入精排器的单条候选文本。, 1, 100000]
  retriever.default.params.secondary_rank_enabled:
    [次级排序, false, 精排成功且阈值过滤完成后，在相近分数内重排。]
  secondary_scorer.default.params.score_band:
    [分数带宽, 0.05, 限定可以互相交换顺序的相关性分数范围。, 0, 1]
  secondary_scorer.default.params.importance_weight:
    [重要度权重, 0.5, 带内打分时记忆重要度的权重。, 0, 100]
  secondary_scorer.default.params.recency_weight:
    [时效性权重, 0.5, 带内打分时记忆新近程度的权重。, 0, 100]
  secondary_scorer.default.params.recency_tau_days:
    [时效衰减天数, 30.0, 按写入时间计算，经过此天数后时效项降到一半。, 0.01, 36500]
base_method_defaults:
  globals: {add_infer: false, vector_enabled: true, graph_enabled: false, rerank_enabled: false,
    layers_index_enabled: false, schema_enabled: false, entity_enabled: false,
    schema_temporal_enabled: false, schema_temporal_force_enabled: false, chunk_size: 1024,
    max_unit_chars: 8000, importance_category_prompt_enabled: false, dedup_top_k: 5,
    dedup_min_similarity: 0.5, dedup_tier_filter: false}
  classifier: {default: {target: keyword}}
  tokenizer: {default: {target: jieba}}
  extractor:
    default:
      target: llm
      params: {extract_batch_size: 10, extractor_min_confidence: 0.5,
        schema_path: /app/agent-memory/examples/entity_schema_locomo_person.json,
        enable_schema_selection: true, schema_validation_attempts: 2}
  evolver:
    default:
      target: orchestrating_evaluation
      params: {dedup_medium_similarity: 0.7, dedup_high_similarity: 0.9}
  constructor: {default: {target: hybrid}}
  query_parser:
    default:
      target: simple
      params: {rewrite_enabled: false, sanitize_enabled: true, sanitize_strip_code: false}
  recaller: {vector: {params: {min_similarity: 0.0}}}
  fuser:
    default:
      target: weighted_rrf
      params: {fusion_rrf_k: 20, fusion_channel_weights: {vector: 2.0, keyword: 1.0}}
  reranker: {default: {target: overlap}}
  retriever:
    default:
      target: pipeline
      params: {over_fetch_factor: 4, over_fetch_floor: 60, recall_max: 200, rerank_max: 50,
        min_score_ratio_uncalibrated: 0.0, min_results: 0, rerank_enabled: false, min_score: 0.0,
        min_score_ratio: 0.0, rerank_max_query_chars: 2000, rerank_max_doc_chars: 4000,
        secondary_rank_enabled: false}
  secondary_scorer:
    default:
      params: {score_band: 0.05, importance_weight: 0.5, recency_weight: 0.5,
        recency_tau_days: 30.0}
feature_packs:
  write_infer:
    label: 写入推理（LLM 抽取 + 去重）
    description: 随写入请求同步调用 LLM 抽取事实、向量去重合并并启用 LLM 记忆分类。
    patch: {globals.add_infer: true, classifier.default.target: llm}
  hybrid_recall:
    label: 向量 + 全文混合召回
    description: 启用 Milvus 向量索引与 Elasticsearch 全文索引混合检索与融合。
    patch: {globals.vector_enabled: true}
  query_rewrite:
    label: 查询改写
    description: 调用 rewrite 模型将用户提问改写为更利于召回的检索文本。
    patch: {query_parser.default.params.rewrite_enabled: true}
  schema_temporal:
    label: 实体 Schema 与时序检索
    description: 自动切换 entity_schema 抽取器与 schema_orchestrating 演进器，开启实体属性时序检索。
    requires: [write_infer]
    patch: {globals.schema_enabled: true, globals.schema_temporal_enabled: true,
      globals.schema_temporal_force_enabled: true, extractor.default.target: entity_schema,
      evolver.default.target: schema_orchestrating}
  entity_recall:
    label: 实体关联召回
    description: 建立实体索引并在召回端启用实体关联扩展通道。
    patch: {globals.entity_enabled: true}
  layered_index:
    label: L0 / L1 分层索引
    description: 为摘要（L0）和要点（L1）构建独立分层全文与向量索引。
    patch: {globals.layers_index_enabled: true}
  api_rerank:
    label: 外部 API 精排
    description: 使用模型预设中配置的外部 Reranker API 对融合候选重新打分（与本机词重叠精排互斥）。
    conflicts: [overlap_rerank]
    patch: {globals.rerank_enabled: true, reranker.default.target: api,
      retriever.default.params.rerank_enabled: true}
  overlap_rerank:
    label: 本机词重叠精排
    description: 启用零外部依赖的本机 overlap 排序器，可叠加重要度与时效性次级排序。
    conflicts: [api_rerank]
    patch: {globals.rerank_enabled: true, reranker.default.target: overlap,
      retriever.default.params.rerank_enabled: true}
base_presets:
  baseline_top50:
    label: 默认日评基线（baseline_top50）
    description: 官方主干默认配置：写入推理 + 向量/全文混合召回 + 加权 RRF。
    feature_packs: [write_infer, hybrid_recall]
  infer_false_keyword:
    label: 关闭写入推理 · 关键词直写（infer_false）
    description: 零写入 LLM 消耗，直接原文入库并走关键词 + 向量混合召回。
    feature_packs: [hybrid_recall]
  schema_temporal:
    label: 实体 Schema 与时序检索
    description: 开启实体 Schema 抽取、实体关联与时序检索分支。
    feature_packs: [write_infer, hybrid_recall, schema_temporal, entity_recall]
  l0_l1_layered:
    label: L0 / L1 分层索引
    description: 在默认基线上开启 L0 摘要与 L1 要点分层索引。
    feature_packs: [write_infer, hybrid_recall, layered_index]
  api_rerank:
    label: 外部 API 精排
    description: 在默认基线上开启外部 API Reranker 精排。
    feature_packs: [write_infer, hybrid_recall, api_rerank]
high_freq_params:
  - {key: fuser.default.target, label: 融合算法, type: enum, default: weighted_rrf,
     requires_pack: null}
  - {key: fuser.default.params.fusion_rrf_k, label: RRF 平滑常数 k, type: integer,
     min: 1, max: 10000, default: 20, requires_pack: null}
  - {key: fuser.default.params.fusion_channel_weights.vector, label: 向量通道权重,
     type: number, min: 0, max: 100, default: 2.0, requires_pack: hybrid_recall}
  - {key: fuser.default.params.fusion_channel_weights.keyword, label: 关键词通道权重,
     type: number, min: 0, max: 100, default: 1.0, requires_pack: null}
  - {key: evolver.default.params.dedup_medium_similarity, label: 去重语义判定阈值,
     type: number, min: 0, max: 1, default: 0.7, requires_pack: write_infer}
  - {key: evolver.default.params.dedup_high_similarity, label: 直接去重阈值,
     type: number, min: 0, max: 1, default: 0.9, requires_pack: write_infer}
  - {key: retriever.default.params.secondary_rank_enabled,
     label: 启用重要度与时效性次级排序, type: boolean, default: false,
     requires_pack: overlap_rerank}
  - key: extractor.default.params.schema_path
    label: 实体 Schema 文件
    type: enum
    choices:
      /app/agent-memory/examples/entity_schema_locomo_person.json: entity_schema_locomo_person.json
      /app/agent-memory/examples/entity_schema_mab.json: entity_schema_mab.json
    default: /app/agent-memory/examples/entity_schema_locomo_person.json
    requires_pack: schema_temporal
targets: {llm: [openai], embedder: [openai, bge_m3], reranker: [api, overlap, llm, bge_reranker],
  tokenizer: [jieba, whitespace], extractor: [entity_schema, llm, agent_llm, team_llm],
  evolver: [schema_orchestrating, orchestrating_evaluation, dynamic], constructor: [hybrid],
  kv_store: [redis, sqlite, postgres, shard_routed], fulltext_store: [elasticsearch],
  vector_store: [milvus, pgvector, opengauss], entity_store: [elasticsearch],
  query_parser: [simple], fuser: [weighted_rrf, rrf, score_max, BM25_scored_fuser],
  retriever: [pipeline]}
choices: {log_level: [DEBUG, INFO, WARNING, ERROR], metric_type: [IP, COSINE, L2],
  consistency_level: [Strong, Session, Bounded, Eventually], refresh: ["wait_for", "true", "false"],
  reranker_dialect: [cohere, dashscope],
  schema_temporal_source_policy: [none, missing, missing_or_incomplete, always]}
ports: {kv_store.default.params.url: REDIS_URL, fulltext_store.default.params.hosts: ES_HOSTS,
  fulltext_store.schema_entities.params.hosts: ES_HOSTS,
  entity_store.default.params.hosts: ES_HOSTS, vector_store.default.params.uri: MEM_EVAL_MILVUS_URI,
  vector_store.schema_entities.params.uri: MEM_EVAL_MILVUS_URI}
names: {fulltext_store.default.params.index: ES_FULLTEXT_INDEX,
  fulltext_store.schema_entities.params.index: ES_FULLTEXT_INDEX_L0,
  entity_store.default.params.index: ES_FULLTEXT_INDEX_L1,
  vector_store.default.params.collection: MEM_EVAL_MILVUS_COLLECTION,
  vector_store.schema_entities.params.collection: MEM_EVAL_MILVUS_COLLECTION_L0}
named_instances: {llm: llm.default, embedder: embedder.default, reranker: reranker.default,
  kv_store: kv_store.default, fulltext_store: fulltext_store.default,
  vector_store: vector_store.default, graph_store: graph_store.default,
  fs_store: filesystem, store_manager: domain}
store_param_groups:
  vector_store:
    - [[milvus], [uri, host, port, token, collection, consistency_level, scope_field_max_length,
        id_max_length, load_timeout]]
    - [[pgvector, opengauss], [dsn, table, schema, index_type, hnsw_m, hnsw_ef_construction,
        ef_search, max_scan_tuples, pool_min_size, pool_max_size, connect_timeout,
        application_name, auto_create_schema, create_metadata_index]]
    - [[pgvector], [create_extension]]
    - [[opengauss], [pool_timeout]]
  kv_store:
    - [[redis], [url, host, port, db, password, space_query_index, space_query_batch_size]]
    - [[sqlite], [db_path, fixed_path]]
    - [[postgres], [dsn, table, schema, pool_min_size, pool_max_size, connect_timeout,
        application_name, auto_create_schema]]
    - [[shard_routed], [resolver, placement_store, table_template, passthrough, relocate_on_update]]
    - [[postgres, redis], [ssl_ca_cert, ssl_verify]]
"""

_STATIC_CATALOG: dict[str, Any] = yaml.safe_load(_STATIC_CATALOG_YAML)
FORBIDDEN_OVERRIDE_SUFFIXES: tuple[str, ...] = tuple(_STATIC_CATALOG["forbidden_suffixes"])
FORBIDDEN_OVERRIDE_EXACT: frozenset[str] = frozenset(_STATIC_CATALOG["forbidden_exact"])
DEPLOYMENT_KEYS: frozenset[str] = frozenset(_STATIC_CATALOG["deployment_keys"])
BASE_METHOD_DEFAULTS: dict[str, Any] = _STATIC_CATALOG["base_method_defaults"]
TARGETS: dict[str, list[str]] = _STATIC_CATALOG["targets"]
CHOICES: dict[str, list[str]] = _STATIC_CATALOG["choices"]
PORTS: dict[str, str] = _STATIC_CATALOG["ports"]
NAMES: dict[str, str] = _STATIC_CATALOG["names"]
NAMED_INSTANCES: dict[str, str] = _STATIC_CATALOG["named_instances"]


def is_forbidden_override_key(key: str) -> bool:
    """Return True if ``key`` is a deployment, model-address, or secret field."""
    if key in FORBIDDEN_OVERRIDE_EXACT:
        return True
    return any(key.endswith(suffix) for suffix in FORBIDDEN_OVERRIDE_SUFFIXES)


def _build_parameters() -> dict[str, dict[str, Any]]:
    fuser_choices = dict(_STATIC_CATALOG["fuser_choices"])
    out: dict[str, dict[str, Any]] = {}
    for key, row in _STATIC_CATALOG["core_params"].items():
        label, default, help_text = row[0], row[1], row[2]
        out[key] = {
            "key": key,
            "label": label,
            "type": param_kind(default, str_kind="enum"),
            "default": default,
            "help": help_text,
            "min": row[3] if len(row) > 3 else None,
            "max": row[4] if len(row) > 4 else None,
            "choices": dict(fuser_choices) if key == "fuser.default.target" else None,
        }
    return out


def _build_feature_packs() -> dict[str, dict[str, Any]]:
    return {
        pack_id: {
            "id": pack_id,
            "label": raw["label"],
            "description": raw["description"],
            "requires": list(raw.get("requires", [])),
            "conflicts": list(raw.get("conflicts", [])),
            "patch": dict(raw["patch"]),
        }
        for pack_id, raw in _STATIC_CATALOG["feature_packs"].items()
    }


def _build_base_presets() -> dict[str, dict[str, Any]]:
    return {
        preset_id: {
            "id": preset_id,
            "label": raw["label"],
            "description": raw["description"],
            "default_cutoff": int(raw.get("default_cutoff", 50)),
            "feature_packs": list(raw["feature_packs"]),
            "overrides": dict(raw.get("overrides", {})),
        }
        for preset_id, raw in _STATIC_CATALOG["base_presets"].items()
    }


def _build_high_freq_params() -> tuple[dict[str, Any], ...]:
    fuser_choices = dict(_STATIC_CATALOG["fuser_choices"])
    return tuple(
        {**raw, "choices": dict(fuser_choices)}
        if raw["key"] == "fuser.default.target"
        else dict(raw)
        for raw in _STATIC_CATALOG["high_freq_params"]
    )


def _build_store_param_targets() -> dict[str, dict[str, tuple[str, ...]]]:
    result: dict[str, dict[str, tuple[str, ...]]] = {}
    for namespace, groups in _STATIC_CATALOG["store_param_groups"].items():
        mapping: dict[str, tuple[str, ...]] = {}
        for targets, keys in groups:
            target_tuple = tuple(targets)
            for key in keys:
                mapping[key] = target_tuple
        result[namespace] = mapping
    return result


PARAMETERS: dict[str, dict[str, Any]] = _build_parameters()
FEATURE_PACKS: dict[str, dict[str, Any]] = _build_feature_packs()
BASE_PRESETS: dict[str, dict[str, Any]] = _build_base_presets()
HIGH_FREQ_PARAMS: tuple[dict[str, Any], ...] = _build_high_freq_params()
STORE_PARAM_TARGETS: dict[str, dict[str, tuple[str, ...]]] = _build_store_param_targets()

_SCHEMA_EVOLVER_KEYS = frozenset(
    yaml.safe_load(
        "[globals.schema_entity_resolution_enabled, globals.schema_entity_merge_decision_enabled,"
        " globals.use_property_merge, evolver.default.params.conflict_consolidate_min_cluster_size]"
    )
)
_NEW_INSTANCE_OWNERS: tuple[str, ...] = tuple(
    yaml.safe_load(
        "[evolver.default, extractor.default, constructor.default, retriever.default,"
        " reranker.default, tokenizer.default, fuser.default, query_parser.default,"
        " feature_extractor.default, associator.default, embedder.default, llm.default,"
        " kv_store.default, fulltext_store.default, fulltext_store.schema_entities,"
        " entity_store.default, vector_store.default, vector_store.schema_entities,"
        " graph_store.default]"
    )
)


def _infer_canvas_targets(path: str) -> list[str] | None:
    vec_sql = (
        path == "globals.evaluation_vector_verify_tls"
        or path.startswith("vector_store.default.params.create_")
        or path == "vector_store.default.params.auto_create_schema"
    )
    kv_pg = path in (
        "globals.evaluation_kv_verify_tls",
        "kv_store.default.params.auto_create_schema",
    )
    schema_evo = path.startswith("evolver.default.params.schema_") or path in _SCHEMA_EVOLVER_KEYS
    ext = ["agent_llm", "team_llm"] if path.endswith("extractor_language") else ["entity_schema"]
    rules: tuple[tuple[bool, list[str]], ...] = (
        (path.startswith("associator.default.params."), ["llm"]),
        (path.startswith("extractor.default.params."), ext),
        (schema_evo, ["schema_orchestrating"]),
        ("tokenizer_jieba_" in path, ["jieba"]),
        ("embedder_bge_" in path, ["bge_m3"]),
        ("reranker_bge_" in path, ["bge_reranker"]),
        (path == "reranker.default.params.enable_resolve", ["llm"]),
        (kv_pg, ["postgres"]),
        (path.endswith("params.fixed_path"), ["sqlite"]),
        (path.endswith("params.relocate_on_update"), ["shard_routed"]),
        (path.endswith("params.create_extension"), ["pgvector"]),
        (vec_sql, ["pgvector", "opengauss"]),
        ("feature_extractor_hanlp_" in path, ["hanlp"]),
        ("feature_extractor_spacy_" in path, ["spacy"]),
    )
    return next((targets for matched, targets in rules if matched), None)


def _canvas_field(
    key: str, owner: str, label: str, default: Any, help_text: str = ""
) -> dict[str, Any]:
    return {
        "key": key,
        "owner": owner,
        "label": label,
        "type": param_kind(default, str_kind="text"),
        "default": default,
        "help": help_text,
    }


def _build_canvas_metadata() -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    source = load_profile_yaml("console_canvas_features.yml")
    components: dict[str, Any] = dict(source["components"])
    tables: dict[str, Any] = deepcopy(source["tables"])
    params: dict[str, dict[str, Any]] = {}
    for owner, entries in source["fields"].items():
        for path, raw_spec in entries.items():
            label, default, *options = raw_spec
            entry = _canvas_field(path, owner, label, default)
            if len(options) == 1:
                entry["type"] = "enum"
                entry["choices"] = {str(v): str(v) or "不使用" for v in options[0]}
            elif options:
                entry["min"], entry["max"] = options[0], options[1]
            params[path] = entry
    for ns, owner in NAMED_INSTANCES.items():
        cols: dict[str, list[str]] = {
            "name": ["新实例名称", "text"],
            "source": ["复制自已装配实例", "text"],
            "new_instance": ["每次创建独立实例", "boolean"],
        }
        if ns == "llm":
            cols["llm_max_tokens"] = ["输出 Token 上限", "integer"]
        tables[f"globals.evaluation_{ns}_instances"] = {
            "owner": owner,
            "label": "具名实例",
            "index": "name",
            "columns": cols,
        }
        ap = f"config_source.default.params.values.{ns}_active"
        params[ap] = _canvas_field(
            ap,
            owner,
            "启动时使用的实例名称",
            "default",
            "可以填写上方新建的实例或已装配的实例名称。",
        )
    for path, tbl in tables.items():
        dval: Any = {} if "index" in tbl else []
        params[path] = {**tbl, "key": path, "type": "records", "default": dval, "help": ""}
    for owner in _NEW_INSTANCE_OWNERS:
        k = f"{owner}.new_instance"
        params[k] = _canvas_field(
            k, owner, "每次装配创建独立实例", False, "关闭时由上游按名称共享此实例。"
        )
    sh_choices = {"": "不使用", "shared": "共享索引", "split": "按分片独立索引"}
    for store in ("vector_store", "entity_store", "fulltext_store", "graph_store"):
        k = f"globals.evaluation_{store}_shard_mode"
        entry = _canvas_field(
            k, f"{store}.default", "索引分片模式", "", "使用分片键值存储的路由和定位记录。"
        )
        entry["type"], entry["choices"] = "enum", dict(sh_choices)
        params[k] = entry
    for path, entry in params.items():
        targets = _infer_canvas_targets(path)
        if targets is not None:
            entry["targets"] = targets
    return components, tables, params


CANVAS_COMPONENTS, TABLES, CANVAS_PARAMETERS = _build_canvas_metadata()
