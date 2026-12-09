"""Typed editor and task bindings for the SDK open-source configuration."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

import yaml

from . import canvas_features
from .memory_overrides import PARAMETERS, apply_engine, ensure_secondary_scorer_instance

EXAMPLE = yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/console_sdk_profile.yml").read_text())
SCHEMAS = ("entity_schema_locomo_person.json", "entity_schema_mab.json")
COMPONENTS = {
    "llm": "LLM", "embedder": "Embedding", "reranker": "精排器", "tokenizer": "分词器",
    "extractor": "抽取器", "evolver": "演进器", "constructor": "索引构建器",
    "kv_store": "键值存储", "fulltext_store": "全文存储", "vector_store": "向量存储",
    "entity_store": "实体存储", "query_parser": "查询解析器", "fuser": "融合器", "retriever": "检索器",
    "chunker": "分块器", "index_builder": "索引构建器", "message_store": "消息存储",
    "dedup": "去重器", "feature_extractor": "特征抽取器", "discloser": "结果展开器",
}
STAGES = {
    "写入与构建": ("evolver", "extractor", "constructor"),
    "查询与检索": ("retriever", "query_parser", "fuser", "reranker", "tokenizer"),
    "模型服务": ("llm", "embedder"),
    "存储后端": ("kv_store", "fulltext_store", "vector_store", "entity_store"),
}
# Named-instance lookups made by the SDK factories. Other params are local settings.
DEPENDENCIES = {
    "extractor": ("llm", "chunker"),
    "evolver": ("extractor", "index_builder", "message_store", "dedup", "llm"),
    "constructor": ("chunker", "embedder"),
    "query_parser": ("tokenizer", "embedder", "feature_extractor", "llm"),
    "retriever": ("query_parser", "fuser", "reranker", "discloser"),
}
LABELS = {
    "schema_enabled": "实体 Schema", "entity_enabled": "实体索引与关联召回", "schema_temporal_enabled": "时序检索",
    "schema_temporal_force_enabled": "强制时序查询", "schema_path": "实体 Schema 文件",
    "enable_schema_selection": "自动选择 Schema", "schema_validation_attempts": "Schema 校验次数",
    "extract_batch_size": "抽取批大小", "vector_enabled": "向量索引", "graph_enabled": "图索引",
    "layers_index_enabled": "分层索引", "rerank_enabled": "启用精排", "log_level": "日志级别",
    "target": "组件实现", "hosts": "ES 服务地址", "index": "索引前缀", "collection": "集合前缀",
    "dim": "向量维度", "metric_type": "距离度量", "consistency_level": "一致性级别", "refresh": "刷新策略",
    "number_of_shards": "主分片数", "number_of_replicas": "副本数", "refresh_interval": "刷新间隔",
    "reasoning_effort": "推理强度", "rewrite_enabled": "查询改写",
    "url": "Redis 地址", "uri": "Milvus 地址", "auto_enabled": "自动时序检索",
    "entity_top_k": "实体召回数", "property_top_k": "属性召回数", "property_top_n": "属性保留数",
    "rrf_k": "时序融合常数", "max_properties_per_entity": "单实体属性上限",
    "property_extension_step": "属性扩展步长", "formatting_enabled": "格式化时序结果",
    "formatting_max_chars": "格式化字符上限", "source_fallback_enabled": "回查原文",
    "source_policy": "原文补充策略", "source_top_k": "原文候选数", "source_ratio": "原文占比",
    "source_max_chars": "原文字符上限", "property_rerank_enabled": "属性精排",
    "direct_property_rerank_enabled": "直接属性精排", "entity_rerank_enabled": "实体精排",
}
HELP = {
    "vector_enabled": "为写入的记忆构建向量索引。", "graph_enabled": "为记忆构建图索引。",
    "layers_index_enabled": "将不同层级的记忆分别写入索引。", "rerank_enabled": "对召回的候选记忆重新评分。",
    "schema_enabled": "按照实体 Schema 从对话中抽取结构化事实。", "entity_enabled": "建立实体索引，供关联召回使用。",
    "schema_temporal_enabled": "允许查询使用实体属性及其时间信息。", "schema_temporal_force_enabled": "为每一道评测查询请求时序检索。",
    "enable_schema_selection": "抽取前先选择与输入内容相关的 Schema 类型。", "schema_path": "选择当前 Agent Memory 版本自带的实体 Schema。",
    "schema_validation_attempts": "限制实体抽取结果的 Schema 校验尝试次数。", "log_level": "选择 SDK 写入日志的最低级别。",
    "target": "选择此组件使用的 SDK 实现。", "index": "为当前任务分配的 ES 索引添加名称前缀。",
    "collection": "为当前任务分配的 Milvus 集合添加名称前缀。", "hosts": "指定此全文或实体索引的 Elasticsearch 服务。",
    "uri": "指定托管此集合的 Milvus 服务。", "url": "指定 Redis 服务和数据库编号。",
    "dim": "设置集合的向量维度，需与 Embedding 输出一致。", "metric_type": "选择比较向量时使用的距离度量。",
    "consistency_level": "选择查询可见的 Milvus 写入一致性级别。", "refresh": "选择 ES 写入后何时让文档可被检索。",
    "number_of_shards": "设置创建实体索引时的主分片数。", "number_of_replicas": "设置创建实体索引时的副本数（单节点评测建议设为 0）。",
    "refresh_interval": "设置新建实体索引的定时刷新间隔（如 50ms、100ms、1s，需短于 10s，留空沿用 ES 默认 1s）。",
    "rewrite_enabled": "调用 LLM 将问题改写为检索文本。",
    "auto_enabled": "允许检索器根据查询判断是否启用时序分支。", "formatting_enabled": "将命中的时序属性格式化为查询上下文。",
    "source_fallback_enabled": "按照原文补充策略回查消息。", "property_rerank_enabled": "对命中的时序属性重新评分。",
    "direct_property_rerank_enabled": "对直接召回的属性候选重新评分。", "entity_rerank_enabled": "对时序检索召回的实体重新评分。",
}
TARGETS = {
    "llm": ["openai"], "embedder": ["openai", "bge_m3"], "reranker": ["api", "overlap", "llm", "bge_reranker"],
    "tokenizer": ["jieba", "whitespace"], "extractor": ["entity_schema", "llm", "agent_llm", "team_llm"],
    "evolver": ["schema_orchestrating", "orchestrating_evaluation", "dynamic"], "constructor": ["hybrid"],
    "kv_store": ["redis", "sqlite", "postgres", "shard_routed"], "fulltext_store": ["elasticsearch"], "vector_store": ["milvus", "pgvector", "opengauss"],
    "entity_store": ["elasticsearch"], "query_parser": ["simple"],
    "fuser": ["weighted_rrf", "rrf", "score_max", "BM25_scored_fuser"], "retriever": ["pipeline"],
}
CHOICES = {"log_level": ["DEBUG", "INFO", "WARNING", "ERROR"], "metric_type": ["IP", "COSINE", "L2"],
           "consistency_level": ["Strong", "Session", "Bounded", "Eventually"], "refresh": ["wait_for", "true", "false"],
           "reranker_dialect": ["cohere", "dashscope"], "schema_temporal_source_policy": ["none", "missing", "missing_or_incomplete", "always"]}
PORTS = {"kv_store.default.params.url": "REDIS_URL",
         "fulltext_store.default.params.hosts": "ES_HOSTS", "fulltext_store.schema_entities.params.hosts": "ES_HOSTS",
         "entity_store.default.params.hosts": "ES_HOSTS", "vector_store.default.params.uri": "MEM2_MILVUS_URI",
         "vector_store.schema_entities.params.uri": "MEM2_MILVUS_URI"}
NAMES = {"fulltext_store.default.params.index": "ES_FULLTEXT_INDEX",
         "fulltext_store.schema_entities.params.index": "ES_FULLTEXT_INDEX_L0", "entity_store.default.params.index": "ES_FULLTEXT_INDEX_L1",
         "vector_store.default.params.collection": "MEM2_MILVUS_COLLECTION", "vector_store.schema_entities.params.collection": "MEM2_MILVUS_COLLECTION_L0"}
_OPTIONAL_BASE_KEYS = frozenset({
    "entity_store.default.params.number_of_replicas",
    "entity_store.default.params.refresh_interval",
})
_REFRESH_INTERVAL_RE = re.compile(r"([1-9][0-9]*)(ms|s|m|h)")
_REFRESH_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def _valid_refresh_interval(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower()
    if not normalized:
        return True
    match = _REFRESH_INTERVAL_RE.fullmatch(normalized)
    if not match:
        return False
    return int(match.group(1)) * _REFRESH_UNIT_SECONDS[match.group(2)] < 10.0


def flatten(doc, prefix=""):
    if not isinstance(doc, dict) or not doc:
        raise ValueError("配置节点需要非空对象")
    for key, value in doc.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise ValueError("SDK 配置键无效")
        path = prefix + key
        if isinstance(value, dict) and path not in canvas_features.TABLES:
            yield from flatten(value, path + ".")
        else:
            yield path, value


def put(doc, path, value):
    *parts, key = path.split(".")
    for part in parts:
        doc = doc.setdefault(part, {})
    doc[key] = value


BASE = dict(flatten(EXAMPLE))


def spec(path, default):
    group, *_, key = path.split(".")
    choices = CHOICES.get(key)
    if key == "target":
        choices = list(dict.fromkeys([default, *TARGETS[group]]))
    elif key == "schema_path":
        choices = ["/app/agent-memory/examples/" + name for name in SCHEMAS]
    elif key.endswith("_api_key"):
        choices = [default, ""]
    elif default == "default":
        choices = ["default"]
    kind = {bool: "boolean", int: "integer", float: "number", str: "text", type(None): "nullable_integer"}[type(default)]
    if key == "llm_temperature":
        kind = "temperature"
    bounds = PARAMETERS.get(path, {})
    low = bounds.get("min", 0 if key in {"min_results", "recall_max", "number_of_replicas"} or kind == "number" else 1)
    high = bounds.get("max", 1 if key.endswith("_ratio") else 1000000)
    short = key.removeprefix("schema_temporal_")
    name = LABELS.get(short, LABELS.get(key, key))
    help_text = bounds.get("help") or HELP.get(key) or HELP.get(short)
    for role, label in (("embedder_", "Embedding"), ("reranker_", "精排"), ("llm_", "LLM")):
        suffix = {"dim": "维度", "model": "模型", "base_url": "地址", "api_key": "凭据引用",
                  "timeout": "超时（秒）", "temperature": "温度", "ssl_verify": "验证 TLS",
                  "max_batch": "批大小", "max_tokens": "输出上限", "dialect": "协议"}
        if key.startswith(role) and key[len(role):] in suffix:
            name = label + " " + suffix[key[len(role):]]
            if key.endswith("_ssl_verify"):
                help_text = "要求此服务使用带证书验证的 HTTPS 连接。"
            elif key.endswith("_api_key"):
                help_text = "引用本次启动时提供的服务凭据。"
            else:
                help_text = "设置" + label + "服务的" + suffix[key[len(role):]] + "。"
    targets = canvas_features.STORE_PARAM_TARGETS.get(group, {}).get(key)
    return dict(key=path, label=bounds.get("label", name), type="enum" if choices else kind,
                choices={v: v or "无凭据" for v in choices} if choices else None,
                default=default, min=low, max=high, help=help_text or path, **({"targets": targets} if targets else {}))


SPECS = {p: spec(p, v) for p, v in BASE.items()}
OPTIONAL = {path: field for path, field in (PARAMETERS | canvas_features.PARAMETERS).items() if path not in BASE}


def catalog(*, method=False):
    nodes, edges = {}, []

    def unit(ident, label, stage, **attrs):
        nodes[ident] = dict(id=ident, label=label, stage=stage, fields=[], **attrs)
        return nodes[ident]

    def link(source, dest, label, when=None):
        edges.append(dict(source=source, dest=dest, label=label, when=when or {}))

    unit("engine", "记忆引擎", "主流程")
    unit("globals", "全局设置", "主流程")
    for stage, components in STAGES.items():
        for component in components:
            for instance in EXAMPLE[component]:
                ident = f"{component}.{instance}"
                name = COMPONENTS[component] + (" · Schema" if instance == "schema_entities" else "")
                unit(ident, name, stage, target=ident + ".target")
    unit("temporal", "时序检索", "查询与检索", gate="globals.schema_temporal_enabled")
    nodes["reranker.default"]["gate"] = "globals.rerank_enabled"

    # A field belongs to exactly one inspector, even when shared via globals.
    for path, spec_ in SPECS.items():
        component, instance, *parts = path.split(".")
        field = dict(spec_)
        ident = f"{component}.{instance}"
        section = "实例参数"
        if component == "globals":
            prefix = instance.split("_", 1)[0]
            if prefix in {"llm", "embedder", "reranker"}:
                ident, section = prefix + ".default", "共享默认值"
            elif instance.startswith("schema_temporal_"):
                ident, section = "temporal", "时序检索"
            elif instance == "rerank_enabled":
                ident, section = "reranker.default", "接入主流程"
            else:
                ident, section = "globals", "流程设置"
        elif parts == ["target"]:
            section = "插件实现"
        elif component == "retriever" and parts[-1].startswith("schema_temporal_"):
            ident, section = "temporal", "检索参数"
        elif parts[-1] in DEPENDENCIES.get(component, ()):
            section = "依赖实例"
            dep = parts[-1]
            dep_component = "constructor" if dep == "index_builder" else dep
            dest = dep_component + "." + field["default"]
            condition = {}
            if component == "query_parser" and dep == "llm":
                dest = "llm.rewrite"
                field["help"] = "评测装配时绑定到 rewrite 模型实例。"
            if dep == "reranker":
                condition = {"globals.rerank_enabled": True}
            if dep == "embedder" and component == "query_parser":
                condition = {"globals.vector_enabled": True}
            # Both supported extractors accept messages directly; this YAML key is unused.
            if component == "extractor" and dep == "chunker":
                field["help"] = "当前两个抽取实现均直接处理消息，此引用保留在 YAML 中。"
            else:
                if dest not in nodes:
                    label = "改写 LLM" if dest == "llm.rewrite" else COMPONENTS[dep]
                    unit(dest, label, "内置依赖", builtin=True)
                link(ident, dest, COMPONENTS[dep] + "实例", condition)
            field["label"] = COMPONENTS[dep] + "实例"
        elif component == "fuser":
            field["targets"] = (["weighted_rrf"] if parts[-1] == "fusion_rrf_k"
                                else ["weighted_rrf", "score_max", "BM25_scored_fuser"])
        elif component == "extractor" and parts[-1] != "extract_batch_size":
            field["targets"] = ["entity_schema"]
        elif component == "reranker":
            field["targets"] = ["api"]
        field["section"] = section
        nodes[ident]["fields"].append(field)

    for dest, label in (("evolver", "写入与演进"), ("constructor", "索引构建"), ("retriever", "查询与检索")):
        link("engine", dest + ".default", label)
    link("retriever.default", "temporal", "时序分支", {"globals.schema_temporal_enabled": True})
    for store in ("fulltext_store.schema_entities", "vector_store.schema_entities"):
        link("temporal", store, "实体召回")
        link("evolver.default", store, "写入 Schema 实体", {"evolver.default.target": "schema_orchestrating"})
    link("constructor.default", "kv_store.default", "保存记忆本体")
    link("constructor.default", "fulltext_store.default", "构建全文索引")
    link("constructor.default", "vector_store.default", "构建向量索引", {"globals.vector_enabled": True})
    link("retriever.default", "kv_store.default", "回读记忆本体")
    link("evolver.default", "embedder.default", "实体向量化", {"evolver.default.target": "schema_orchestrating"})
    link("temporal", "kv_store.default", "读取时序属性索引")
    link("constructor.default", "entity_store.default", "构建实体索引", {"globals.entity_enabled": True})
    if method:
        for ident, (label, stage, parent) in canvas_features.COMPONENTS.items():
            if ident not in nodes:
                unit(ident, label, stage, fixed=True, advanced=True)
            link(parent, ident, label)
        for ident, label, stage, parent in (
            ("chunker.default", "分块器", "写入与构建", "constructor.default"),
            ("associator.default", "关联器", "写入与构建", "evolver.default"),
            ("feature_extractor.default", "检索特征抽取器", "查询与检索", "query_parser.default"),
            ("dedup.default", "去重器", "写入与构建", "evolver.default"),
            ("secondary_scorer.default", "次级排序器", "查询与检索", "retriever.default"),
        ):
            if ident not in nodes:
                unit(ident, label, stage)
            nodes[ident].update(builtin=False, fixed=True, stage=stage)
            if not any(e["source"] == parent and e["dest"] == ident for e in edges):
                link(parent, ident, label)
        for ident in ("chunker.default", "associator.default"):
            nodes[ident]["target"] = ident + ".target"
    return {"example": EXAMPLE, "nodes": list(nodes.values()), "edges": edges,
            "store_param_targets": canvas_features.STORE_PARAM_TARGETS,
            "yaml": yaml.safe_dump(EXAMPLE, allow_unicode=True, sort_keys=False)}


def valid_address(path, value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False
    redis = path.startswith("kv_store.")
    return bool(
        url.scheme in (("redis",) if redis else ("http", "https"))
        and url.hostname and port != 0
        and url.username is None and url.password is None
        and not (url.query or url.fragment or "$" in value)
        and (not redis or re.fullmatch(r"/?(?:[0-9]|1[0-5])?", url.path))
    )


def validate(doc):
    values = dict(flatten(doc))
    keys = sorted(
        (BASE.keys() - _OPTIONAL_BASE_KEYS - values.keys())
        | (values.keys() - BASE.keys() - OPTIONAL.keys())
    )
    if keys:
        raise ValueError("SDK 配置字段缺失或未知：" + ", ".join(keys[:8]))
    for path, value in values.items():
        f = SPECS.get(path) or OPTIONAL[path]
        if isinstance(value, str) and value == f["default"]:
            continue
        kind = f["type"]
        if kind == "records":
            canvas_features.validate_records(path, value)
            continue
        if kind == "enum":
            valid = isinstance(value, str) and value in f["choices"]
        elif kind == "boolean":
            valid = type(value) is bool
        elif kind in ("integer", "nullable_integer", "number", "temperature"):
            valid = ((value is None and kind == "nullable_integer") or
                     (type(value) in ((int, float) if kind in ("number", "temperature") else (int,))
                      and math.isfinite(value) and (0 if kind == "temperature" else f["min"]) <= value <= (2 if kind == "temperature" else f["max"])))
        elif path in PORTS or path.endswith("_base_url"):
            valid = valid_address(path, value)
        elif path in NAMES:
            valid = isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", value)
        elif path.endswith(".refresh_interval"):
            valid = _valid_refresh_interval(value)
        elif path in canvas_features.PARAMETERS:
            valid = isinstance(value, str) and len(value) <= 240 and "$" not in value and all(ord(c) >= 32 for c in value)
        else:
            valid = isinstance(value, str) and re.fullmatch(r"[\w./:+-]{1,160}", value)
        if not valid:
            raise ValueError(f"{path} 的值不符合该配置项约束")
    if values["globals.schema_temporal_enabled"] and not values["globals.schema_enabled"]:
        raise ValueError("时序检索需要先开启实体 Schema")
    if values["globals.schema_enabled"] and (values["extractor.default.target"] != "entity_schema" or
                                             values["evolver.default.target"] != "schema_orchestrating"):
        raise ValueError("实体 Schema 需要 entity_schema 抽取器和 schema_orchestrating 演进器")
    for kind in ("default", "schema_entities"):
        if values[f"vector_store.{kind}.params.dim"] != values["globals.embedder_dim"]:
            raise ValueError("Milvus 集合维度必须等于 Embedding 维度")
    for port in ("ES_HOSTS", "MEM2_MILVUS_URI"):
        if len({values[k] for k, v in PORTS.items() if v == port}) > 1:
            raise ValueError("同一任务的同类存储实例需要共享服务地址，各实例使用独立索引或集合")
    return doc


def convert(body):
    if set(body) == {"yaml"} and isinstance(body["yaml"], str):
        from yaml.tokens import AliasToken, AnchorToken, TagToken
        try:
            if any(isinstance(t, (AliasToken, AnchorToken, TagToken)) for t in yaml.scan(body["yaml"])):
                raise ValueError("请使用普通 YAML 键值配置")
            node = yaml.compose(body["yaml"])
            def check(n, depth=0):
                if depth > 12 or not isinstance(n, (yaml.MappingNode, yaml.SequenceNode, yaml.ScalarNode)):
                    raise ValueError("SDK 配置层级或类型无效")
                if isinstance(n, yaml.SequenceNode):
                    for item in n.value:
                        check(item, depth + 1)
                if isinstance(n, yaml.MappingNode):
                    keys = [k.value for k, _ in n.value if isinstance(k, yaml.ScalarNode)]
                    if len(set(keys)) != len(n.value):
                        raise ValueError("SDK 配置存在重复或无效的键")
                    for _, item in n.value:
                        check(item, depth + 1)
            check(node)
            profile = yaml.safe_load(body["yaml"])
        except (yaml.YAMLError, RecursionError) as exc:
            mark = getattr(exc, "problem_mark", None)
            raise ValueError(f"YAML 格式错误（行 {mark.line + 1}）" if mark else "YAML 格式错误") from None
    elif set(body) == {"profile"}:
        profile = body["profile"]
    else:
        raise ValueError("需要 YAML 文本或 SDK 配置对象")
    validate(profile)
    return {"profile": profile, "yaml": yaml.safe_dump(profile, sort_keys=False, allow_unicode=True)}


def digest(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def resolve(value, path, env, fallback):
    if value == BASE[path] and isinstance(value, str) and value.startswith("${"):
        var = value[2:-1].split(":-")[0]
        return env.get(var) or fallback
    return value


def llm_endpoint(doc, basic_endpoint, env):
    return resolve(doc["globals"]["llm_base_url"], "globals.llm_base_url", env, basic_endpoint)


def bind(doc, cfg, env):
    """Resolve public bindings once for the worker; never expand a secret into a file."""
    vals = dict(flatten(validate(doc)))
    get = lambda p, fallback: resolve(vals[p], p, env, fallback)
    model = get("globals.llm_model", cfg["model"])
    endpoint = llm_endpoint(doc, cfg["endpoint"], env)
    embedding = {"model": get("globals.embedder_model", env.get("EMBED_MODEL_NAME") or "bge-m3:567m"),
                 "endpoint": get("globals.embedder_base_url", env.get("EMBED_BASE_URL") or "http://127.0.0.1:11434/v1"),
                 "dimensions": vals["globals.embedder_dim"], "attempt_timeout_seconds": vals["globals.embedder_timeout"],
                 "deadline_seconds": vals["globals.embedder_timeout"]}
    effort = get("llm.default.params.reasoning_effort", "")
    llm = {"model": model, "endpoint": endpoint, "max_tokens": vals["globals.llm_max_tokens"] or cfg["max_tokens"],
           "temperature": float(get("globals.llm_temperature", 0.01)), "thinking_enabled": bool(effort),
           "reasoning_effort": effort, "attempt_timeout_seconds": vals["globals.llm_timeout"],
           "qa_timeout_seconds": vals["globals.llm_timeout"], "deadline_seconds": vals["globals.llm_timeout"]}
    rank = {k: get(f"reranker.default.params.{k}", get("globals."+k, "")) for k in ("reranker_model", "reranker_base_url")}
    if (vals["globals.rerank_enabled"] and vals["reranker.default.target"] == "api"
            and not all(rank.values())):
        raise ValueError("请填写外部精排模型和服务地址，或配置 AML_RERANK_MODEL、AML_RERANK_BASE_URL")
    for role, address in (("llm", endpoint), ("embedder", embedding["endpoint"]), ("reranker", rank["reranker_base_url"])):
        if address:
            url = urlsplit(address)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError(f"{role} 需要无凭据的 HTTP(S) 服务地址")
            tls = vals["reranker.default.params.reranker_ssl_verify"] if role == "reranker" else vals["globals."+role+"_ssl_verify"]
            if tls and url.scheme != "https":
                raise ValueError(f"{role} 开启 TLS 验证时需要 HTTPS 地址")
    storage = {"REDIS_URL": f"redis://127.0.0.1:{cfg['redis_port']}",
               "ES_HOSTS": f"http://127.0.0.1:{cfg['es_port']}", "MEM2_MILVUS_URI": f"http://127.0.0.1:{cfg['milvus_port']}"}
    for path, var in PORTS.items():
        storage[var] = get(path, storage[var])
        if not valid_address(path, storage[var]):
            raise ValueError(f"{path} 需要无凭据的服务地址")
    prefixes = {var: get(path, "") for path, var in NAMES.items()}
    if any(v and not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", v) for v in prefixes.values()):
        raise ValueError("索引和集合前缀需要小写字母、数字或下划线")
    return llm, embedding, {"rank": rank, "storage": storage, "prefixes": prefixes}


def method_fields(doc):
    return {p: v for p, v in flatten(doc) if p not in PORTS and p not in NAMES
            and p.removeprefix("globals.") not in canvas_features.DEPLOYMENT_KEYS
            and not p.endswith(("_base_url", "_api_key", "_ssl_verify", "_timeout", "log_level"))}


_EVOLVER_STAGE_LLM_SLOTS = (
    ("dedup_single_llm", "dedup"),
    ("dedup_batch_llm", "dedup_batch"),
    ("merge_llm", "merge"),
)
_LLM_EXTRACTOR_TARGETS = frozenset({"llm", "entity_schema", "agent_llm", "team_llm", "dynamic_llm"})


def bind_evaluation_stage_llms(memory: dict) -> None:
    """Ensure evaluation evolver and query_parser instances have explicit stage LLM bindings."""
    llm_ns = memory.get("llm") if isinstance(memory.get("llm"), dict) else {}
    evolvers = memory.get("evolver")
    if isinstance(evolvers, dict):
        for name, spec in list(evolvers.items()):
            if isinstance(spec, str) and spec in ("orchestrating", "orchestrating_evaluation"):
                spec = evolvers[name] = {"target": "orchestrating_evaluation", "params": {}}
            if not isinstance(spec, dict):
                continue
            if spec.get("target") not in ("orchestrating", "orchestrating_evaluation"):
                continue
            spec["target"] = "orchestrating_evaluation"
            params = spec.setdefault("params", {})
            base_llm = params.get("llm")
            for param_key, stage_name in _EVOLVER_STAGE_LLM_SLOTS:
                if params.get(param_key) is not None:
                    continue
                if base_llm in (None, "", "default") and stage_name in llm_ns:
                    params[param_key] = stage_name
                elif base_llm:
                    params[param_key] = deepcopy(base_llm)
                elif "default" in llm_ns:
                    params[param_key] = "default"
    parsers = memory.get("query_parser")
    if isinstance(parsers, dict) and "rewrite" in llm_ns:
        for spec in parsers.values():
            if not isinstance(spec, dict):
                continue
            params = spec.get("params")
            if isinstance(params, dict) and params.get("llm") == "default":
                params["llm"] = "rewrite"
    for ns, stage_name in (
        ("classifier", "classify"),
        ("abstractor", "abstract"),
        ("associator", "associate"),
    ):
        section = memory.get(ns)
        if not isinstance(section, dict):
            continue
        for name, spec in list(section.items()):
            if isinstance(spec, str) and spec == "llm":
                spec = section[name] = {"target": "llm", "params": {}}
            if not isinstance(spec, dict) or spec.get("target") != "llm":
                continue
            params = spec.setdefault("params", {})
            cur_llm = params.get("llm")
            if cur_llm in (None, "", "default") and stage_name in llm_ns:
                params["llm"] = stage_name
            elif cur_llm in (None, "") and "default" in llm_ns:
                params["llm"] = "default"


def validate_evaluation_memory_bindings(memory: dict) -> None:
    """Fail closed when an evaluation memory config would silently fall back to EchoLLM."""
    if not isinstance(memory, dict):
        return
    llm_ns = memory.get("llm") if isinstance(memory.get("llm"), dict) else {}

    def _check_llm_ref(owner: str, field: str, ref: object, *, required: bool) -> None:
        if ref is None or ref == "":
            if required:
                raise ValueError(
                    f"评测配置校验失败：{owner}.params.{field} 未绑定 LLM 实例（禁止静默回退到 echo）"
                )
            return
        if isinstance(ref, str):
            if ref == "echo":
                raise ValueError(
                    f"评测配置校验失败：{owner}.params.{field} 绑定了占位实现 'echo'"
                )
            if ref not in llm_ns:
                raise ValueError(
                    f"评测配置校验失败：{owner}.params.{field} 引用了未装配的 LLM 实例 {ref!r}"
                )
            target_spec = llm_ns[ref]
            target_name = target_spec if isinstance(target_spec, str) else (
                target_spec.get("target") if isinstance(target_spec, dict) else None
            )
            if target_name == "echo":
                raise ValueError(
                    f"评测配置校验失败：{owner}.params.{field} 指向的 LLM 实例 {ref!r} 使用了占位实现 'echo'"
                )
        elif isinstance(ref, dict):
            if not ref.get("target"):
                raise ValueError(
                    f"评测配置校验失败：{owner}.params.{field} 内联 LLM 缺少 target"
                )
            if ref.get("target") == "echo":
                raise ValueError(
                    f"评测配置校验失败：{owner}.params.{field} 内联 LLM 使用了占位实现 'echo'"
                )

    for name, spec in (memory.get("evolver") or {}).items():
        if not isinstance(spec, dict):
            continue
        target = spec.get("target")
        params = spec.get("params") if isinstance(spec.get("params"), dict) else {}
        if target == "orchestrating_evaluation":
            for param_key, _ in _EVOLVER_STAGE_LLM_SLOTS:
                _check_llm_ref(f"evolver.{name}", param_key, params.get(param_key), required=True)
        elif target in {"schema_orchestrating", "dynamic"}:
            _check_llm_ref(f"evolver.{name}", "llm", params.get("llm"), required=True)

    for name, spec in (memory.get("extractor") or {}).items():
        if not isinstance(spec, dict):
            continue
        if spec.get("target") in _LLM_EXTRACTOR_TARGETS:
            params = spec.get("params") if isinstance(spec.get("params"), dict) else {}
            _check_llm_ref(f"extractor.{name}", "llm", params.get("llm"), required=True)

    for ns in ("abstractor", "associator", "classifier"):
        for name, spec in (memory.get(ns) or {}).items():
            if not isinstance(spec, dict):
                continue
            if spec.get("target") == "llm":
                params = spec.get("params") if isinstance(spec.get("params"), dict) else {}
                _check_llm_ref(f"{ns}.{name}", "llm", params.get("llm"), required=True)

    for name, spec in (memory.get("query_parser") or {}).items():
        if not isinstance(spec, dict):
            continue
        params = spec.get("params") if isinstance(spec.get("params"), dict) else {}
        rewrite_enabled = params.get("rewrite_enabled")
        if rewrite_enabled is True or str(rewrite_enabled).strip().lower() == "true":
            _check_llm_ref(f"query_parser.{name}", "llm", params.get("llm"), required=True)


def assemble(base, doc, bindings, target, sut):
    """Bind the supplied public SDK document to the evaluation model transport and allocated stores."""
    llm = {key: getattr(target.llm, key) for key in ("model", "temperature", "max_tokens", "reasoning_effort", "thinking_enabled")}
    return assemble_settings(base, doc, bindings, llm, target.embedding.model, target.system_params, sut)


def assemble_settings(base, doc, bindings, llm, embedding_model, system_params, sut):
    """Produce the native configuration from frozen settings without starting a service."""
    memory = deepcopy(doc)
    if "vector" in memory.get("recaller", {}):
        instance = memory["recaller"]["vector"]
        reference = base.get("recaller", {}).get("vector", {})
        if isinstance(reference, str):
            reference = {"target": reference}
        instance.setdefault("target", reference.get("target", "vector"))
        instance["params"] = {**reference.get("params", {}), **instance.get("params", {})}
    retriever = memory["retriever"]["default"]["params"]
    if retriever.get("secondary_rank_enabled") or "secondary_scorer" in memory:
        ensure_secondary_scorer_instance(memory)
        retriever.setdefault("secondary_scorer", "default")
    g = memory["globals"]
    schema = Path(sut) / "examples" / Path(memory["extractor"]["default"]["params"]["schema_path"]).name
    schema_bytes = schema.read_bytes()
    args = memory["extractor"]["default"]["params"]
    args["schema_path"] = str(schema)
    args["extractor_max_attempts"] = base["extractor"]["default"]["params"]["extractor_max_attempts"]
    if memory["extractor"]["default"]["target"] == "entity_schema":
        args["schema_batch_size"] = args.pop("extract_batch_size")
    g.update(llm_model=llm["model"], llm_base_url="${API_BASE}", llm_api_key="${API_KEY}" if g["llm_api_key"] else "no-auth",
             llm_temperature=llm["temperature"], llm_max_tokens=llm["max_tokens"],
             llm_reasoning_effort=llm["reasoning_effort"], llm_thinking_enabled=llm["thinking_enabled"],
             llm_token_limit_enabled=doc["globals"]["llm_max_tokens"] is not None,
             embedder_model=embedding_model, embedder_base_url="${EMBED_BASE_URL}",
             embedder_api_key="${EMBED_API_KEY}" if g["embedder_api_key"] else "no-auth",
             embedder_send_dimensions=False, add_infer=system_params["infer"])
    # Reuse the stage-specific model transport, cache, and attempts used by this workbench.
    g.update({k: v for k, v in base["globals"].items() if any(k.startswith(r) for r in
              ("construction_llm_", "qa_llm_", "query_rewrite_llm_", "embedding_", "empty_output_"))})
    memory["llm"] = deepcopy(base["llm"])
    if "new_instance" in doc["llm"]["default"]:
        memory["llm"]["default"]["new_instance"] = doc["llm"]["default"]["new_instance"]
    if memory["embedder"]["default"]["target"] != "bge_m3":
        memory["embedder"] = deepcopy(base["embedder"])
        if "new_instance" in doc["embedder"]["default"]:
            memory["embedder"]["default"]["new_instance"] = doc["embedder"]["default"]["new_instance"]
    memory["query_parser"]["default"]["params"]["llm"] = "rewrite"
    if system_params["classifier"] == "keyword":
        memory["classifier"] = {"default": {"target": "keyword"}}
    rank = memory["reranker"]["default"]["params"]
    # Instance values take precedence over global defaults. The stored configuration contains
    # references only; the worker receives the selected role's key at launch.
    for d in (g, rank):
        d.update(bindings["rank"])
        d["reranker_api_key"] = "${MINI8_RERANK_KEY}" if d["reranker_api_key"] else "no-auth"
    for path, var in {**PORTS, **NAMES}.items():
        put(memory, path, "${" + var + "}")
    if not g["schema_enabled"] and memory["extractor"]["default"]["target"] == "llm":
        args.pop("schema_path", None)
    apply_engine(memory, system_params["engine"])
    if doc.get("engine", {}).get("default", {}).get("params"):
        memory["engine"]["default"]["params"].update(doc["engine"]["default"]["params"])
    canvas_features.bind_native(memory, base, dict(flatten(doc)), sut)
    bind_evaluation_stage_llms(memory)
    validate_evaluation_memory_bindings(memory)
    return {"memory_api": memory, "entity_schema_sha256": hashlib.sha256(schema_bytes).hexdigest()}
