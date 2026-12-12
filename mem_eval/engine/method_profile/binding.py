"""Pure YAML-backed SDK profile, canvas-feature schema, validation, and identity."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from typing import Any, TypeGuard
from urllib.parse import urlsplit

import yaml

from .catalog import (
    CANVAS_COMPONENTS,
    CANVAS_PARAMETERS,
    CHOICES,
    DEPLOYMENT_KEYS,
    EXAMPLE,
    NAMES,
    PARAMETERS,
    PORTS,
    SCHEMAS,
    STORE_PARAM_TARGETS,
    TABLES,
    TARGETS,
    param_kind,
)

_OPTIONAL_BASE_KEYS = frozenset(
    {
        "entity_store.default.params.number_of_replicas",
        "entity_store.default.params.refresh_interval",
    }
)
_REFRESH_INTERVAL_RE = re.compile(r"([1-9][0-9]*)(ms|s|m|h)")
_REFRESH_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def is_strict_int(value: Any) -> TypeGuard[int]:
    """Return True when ``value`` is an ``int`` and not a ``bool``."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_finite_number(value: Any) -> TypeGuard[int | float]:
    """Return True when ``value`` is a finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def flatten(doc: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Yield ``(dotted_path, leaf_value)`` pairs from an SDK profile mapping."""
    if not isinstance(doc, dict) or not doc:
        raise ValueError("配置节点需要非空对象")
    for key, value in doc.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise ValueError("SDK 配置键无效")
        path = prefix + key
        if isinstance(value, dict) and path not in TABLES:
            yield from flatten(value, path + ".")
        else:
            yield path, value


def put(doc: dict[str, Any], path: str, value: Any) -> None:
    """Assign ``value`` into nested ``doc`` following a dotted ``path``."""
    *parts, key = path.split(".")
    cur = doc
    for part in parts:
        cur = cur.setdefault(part, {})
    cur[key] = value


BASE: dict[str, Any] = dict(flatten(EXAMPLE))


def _spec_kind(default: Any, key: str) -> str:
    if key == "llm_temperature":
        return "temperature"
    if default is None:
        return "nullable_integer"
    return param_kind(default, str_kind="text")


def _build_spec(path: str, default: Any) -> dict[str, Any]:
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
    kind = _spec_kind(default, key)
    bounds = PARAMETERS.get(path, {})
    zero_min = key in {"min_results", "recall_max", "number_of_replicas"} or kind == "number"
    low = bounds.get("min", 0 if zero_min else 1)
    high = bounds.get("max", 1 if key.endswith("_ratio") else 1000000)
    targets = STORE_PARAM_TARGETS.get(group, {}).get(key)
    result: dict[str, Any] = {
        "key": path,
        "label": bounds.get("label", key),
        "type": "enum" if choices else kind,
        "choices": {v: v or "无凭据" for v in choices} if choices else None,
        "default": default,
        "min": low,
        "max": high,
        "help": bounds.get("help") or path,
    }
    if targets:
        result["targets"] = targets
    return result


SPECS: dict[str, dict[str, Any]] = {p: _build_spec(p, v) for p, v in BASE.items()}
OPTIONAL: dict[str, dict[str, Any]] = {
    path: field for path, field in (PARAMETERS | CANVAS_PARAMETERS).items() if path not in BASE
}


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


def valid_address(path: str, value: Any) -> bool:
    """Validate a credential-free HTTP(S) or Redis service address."""
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False
    is_redis = path.startswith("kv_store.")
    allowed_schemes = ("redis",) if is_redis else ("http", "https")
    if url.scheme not in allowed_schemes or not url.hostname or port == 0:
        return False
    if url.username is not None or url.password is not None:
        return False
    if url.query or url.fragment or "$" in value:
        return False
    return not is_redis or bool(re.fullmatch(r"/?(?:[0-9]|1[0-5])?", url.path))


def _valid_numeric_sdk_value(kind: str, value: Any, spec: Mapping[str, Any]) -> bool:
    if value is None:
        return kind == "nullable_integer"
    is_float_kind = kind in ("number", "temperature")
    if is_float_kind and not is_finite_number(value):
        return False
    if not is_float_kind and not is_strict_int(value):
        return False
    low = 0 if kind == "temperature" else spec["min"]
    high = 2 if kind == "temperature" else spec["max"]
    return bool(low <= value <= high)


def _valid_sdk_leaf(path: str, value: Any, spec: Mapping[str, Any]) -> bool:
    kind = spec["type"]
    if kind == "enum":
        return isinstance(value, str) and value in spec["choices"]
    if kind == "boolean":
        return isinstance(value, bool)
    if kind in ("integer", "nullable_integer", "number", "temperature"):
        return _valid_numeric_sdk_value(kind, value, spec)
    if path in PORTS or path.endswith("_base_url"):
        return valid_address(path, value)
    if path in NAMES:
        return isinstance(value, str) and bool(re.fullmatch(r"[a-z][a-z0-9_]{0,31}", value))
    if path.endswith(".refresh_interval"):
        return _valid_refresh_interval(value)
    if path in CANVAS_PARAMETERS:
        if not isinstance(value, str) or len(value) > 240 or "$" in value:
            return False
        return all(ord(ch) >= 32 for ch in value)
    return isinstance(value, str) and bool(re.fullmatch(r"[\w./:+-]{1,160}", value))


def validate_sdk_profile(doc: Any) -> dict[str, Any]:
    """Validate an SDK Canvas profile document against bundled schema constraints."""
    values = dict(flatten(doc))
    missing_or_extra = sorted(
        (BASE.keys() - _OPTIONAL_BASE_KEYS - values.keys())
        | (values.keys() - BASE.keys() - OPTIONAL.keys())
    )
    if missing_or_extra:
        raise ValueError("SDK 配置字段缺失或未知：" + ", ".join(missing_or_extra[:8]))
    for path, value in values.items():
        spec = SPECS.get(path) or OPTIONAL[path]
        if isinstance(value, str) and value == spec["default"]:
            continue
        if spec["type"] == "records":
            validate_records(path, value)
            continue
        if not _valid_sdk_leaf(path, value, spec):
            raise ValueError(f"{path} 的值不符合该配置项约束")
    if values["globals.schema_temporal_enabled"] and not values["globals.schema_enabled"]:
        raise ValueError("时序检索需要先开启实体 Schema")
    schema_bad = (
        values["extractor.default.target"] != "entity_schema"
        or values["evolver.default.target"] != "schema_orchestrating"
    )
    if values["globals.schema_enabled"] and schema_bad:
        raise ValueError("实体 Schema 需要 entity_schema 抽取器和 schema_orchestrating 演进器")
    for kind in ("default", "schema_entities"):
        if values[f"vector_store.{kind}.params.dim"] != values["globals.embedder_dim"]:
            raise ValueError("Milvus 集合维度必须等于 Embedding 维度")
    for port in ("ES_HOSTS", "MEM_EVAL_MILVUS_URI"):
        if len({values[k] for k, v in PORTS.items() if v == port}) > 1:
            raise ValueError("同一任务的同类存储实例需要共享服务地址，各实例使用独立索引或集合")
    return doc


def method_tree(tree: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep copy of ``tree`` stripped of deployment-only global keys."""
    result = deepcopy(dict(tree))
    for key in DEPLOYMENT_KEYS:
        result.get("globals", {}).pop(key, None)
    return result


def _strip_sql_ssl_verify(instance: dict[str, Any]) -> None:
    to_visit = [instance]
    while to_visit:
        spec = to_visit.pop()
        args = spec.get("params", {})
        target = spec.get("target")
        if target in {"postgres", "pgvector", "opengauss"}:
            args.pop("ssl_verify", None)
        elif target == "shard_routed":
            for sub in (args.get("inner"), args.get("table_template")):
                if isinstance(sub, dict):
                    to_visit.append(sub)


def split_launch_identity(
    params: Mapping[str, Any],
    memory: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Strip transport and TLS policy from method state, returning deployment overrides."""
    clean_params = deepcopy(dict(params))
    deployed: dict[str, Any] = {}
    overrides = clean_params.get("canonical_profile", {}).get("overrides", {})
    for entries in (overrides, clean_params.get("memory_overrides", {})):
        for key in DEPLOYMENT_KEYS:
            path = "globals." + key
            if path in entries:
                deployed[key] = entries.pop(path)
    clean_memory = deepcopy(dict(memory))
    tree = clean_memory["memory_api"]
    for key in DEPLOYMENT_KEYS:
        if key in tree.get("globals", {}):
            deployed[key] = tree["globals"].pop(key)
    for namespace in ("kv_store", "vector_store"):
        for instance in tree.get(namespace, {}).values():
            if isinstance(instance, dict):
                _strip_sql_ssl_verify(instance)
    return clean_params, clean_memory, deployed


def prune_storage_params(namespace: str, instance: dict[str, Any]) -> None:
    """Drop backend-specific storage params that do not apply to the chosen target."""
    targets = STORE_PARAM_TARGETS[namespace]
    target = instance.get("target")
    if not any(target in options for options in targets.values()):
        return
    params = instance.get("params", {})
    for key in list(params.keys() & targets.keys()):
        if target not in targets[key]:
            del params[key]


def shard_names(value: str) -> list[str]:
    """Parse and validate comma-separated shard names."""
    names = [part.strip() for part in value.split(",")]
    valid_len = 1 <= len(names) <= 16 and len(set(names)) == len(names)
    if not valid_len or not all(re.fullmatch(r"[a-z][a-z0-9_]{0,20}", name) for name in names):
        raise ValueError("分片名称必须唯一，使用小写字母、数字和下划线，最多 16 个")
    return names


def _valid_record_cell(kind: Any, val: Any) -> bool:
    if isinstance(kind, list):
        return val in kind
    if kind == "boolean":
        return isinstance(val, bool)
    if kind == "integer":
        return is_strict_int(val) and 0 <= val <= 100000
    if kind == "temperature":
        return is_finite_number(val) and 0 <= float(val) <= 2
    if kind == "probability":
        if isinstance(val, bool) or not isinstance(val, (str, float, int)):
            return False
        return bool(re.fullmatch(r"(?:0(?:\.\d+)?|1(?:\.0+)?)", str(val)))
    if kind == "decisions":
        allowed = ("add", "update", "supersede", "noop")
        return isinstance(val, list) and bool(val) and all(v in allowed for v in val)
    if kind == "strings":
        if not isinstance(val, list) or len(val) > 128:
            return False
        return all(isinstance(s, str) and len(s) <= 512 and "${" not in s for s in val)
    return isinstance(val, str) and len(val) <= 512 and "${" not in val


def _validate_memory_classes(value: list[dict[str, Any]]) -> None:
    if value and sum(r.get("fallback") is True for r in value) != 1:
        raise ValueError("归属路由必须恰有一个兜底类别")
    for row in value:
        needs_space = not row.get("record_only") and not row.get("no_fallback")
        bad_space = needs_space and (
            not row.get("owner") or ("{" + row["owner"] + "}") not in row.get("space_template", "")
        )
        if not row.get("name") or bad_space:
            raise ValueError("归属类别需要名称，独立空间的模板必须引用归属维度，例如 user-{user}")


def _validate_named_instance_rows(path: str, value: Mapping[str, Any]) -> None:
    for name, row in value.items():
        bad_name = not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name)
        bad_src = not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", row.get("source", ""))
        if bad_name or bad_src:
            raise ValueError(f"{path} 需要有效的新实例名和来源实例名")
        if "llm_max_tokens" in row and row["llm_max_tokens"] < 1:
            raise ValueError("LLM 具名实例的输出 Token 上限必须大于 0")


def _validate_records_semantics(path: str, value: Any) -> None:
    if path.endswith("memory_classes"):
        _validate_memory_classes(value)
    elif path == "privacy.default.params.levels":
        if any(not r.get("name") or "rank" not in r for r in value):
            raise ValueError("隐私规则 · 每个敏感级别需要名称和顺序")
    elif path == "privacy.default.params.rules":
        if any(not (r.get("keywords") or r.get("patterns")) for r in value):
            raise ValueError("隐私规则 · 每条检测规则需要匹配词或正则表达式")
    elif path == "continuity.default.params.relation_types":
        for name, row in value.items():
            has_dir = "direction" in row or "symmetric" in row
            mismatch = row.get("symmetric", False) != (row.get("direction", "forward") == "both")
            if has_dir and mismatch:
                raise ValueError(f"任务接续 · 对称关系 {name} 的方向必须为 both")
    elif path == "globals.evaluation_llm_role_settings":
        if any(not row or row.get("llm_max_tokens", 1) < 1 for row in value.values()):
            raise ValueError("分角色冻结模型参数 · 每个实例需要有效的参数，输出上限必须大于 0")
    elif path.endswith("_instances"):
        _validate_named_instance_rows(path, value)


def validate_records(path: str, value: Any) -> None:
    """Validate structured table/record overrides declared in ``TABLES``."""
    table = TABLES[path]
    indexed = "index" in table
    if not isinstance(value, dict if indexed else list) or len(value) > 128:
        raise ValueError(f"{path} 的规则集合格式或数量无效")
    entries = value.items() if isinstance(value, dict) else enumerate(value)
    for name, raw_row in entries:
        if indexed:
            bad_id = not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,100}", name)
            if bad_id or name in ("constructor", "__proto__", "prototype"):
                raise ValueError(f"{path} 包含非法规则名称")
        row = {table["scalar"]: raw_row} if table.get("scalar") else raw_row
        if not isinstance(row, dict):
            raise ValueError(f"{path} 的每一行必须是对象")
        leaves: dict[str, Any] = {}
        for key, val in row.items():
            if isinstance(val, dict):
                for sub, sub_val in val.items():
                    leaves[f"{key}.{sub}"] = sub_val
            else:
                leaves[key] = val
        for key, val in leaves.items():
            column = table["columns"].get(key)
            if not column or key == table.get("index"):
                raise ValueError(f"{path} 包含未知列 {key}")
            if not _valid_record_cell(column[1], val):
                raise ValueError(f"{path}.{key} 的值无效")
    _validate_records_semantics(path, value)


_SDK_GRAPH_META: dict[str, Any] = yaml.safe_load(
    """
components: {llm: LLM, embedder: Embedding, reranker: 精排器, tokenizer: 分词器,
  extractor: 抽取器, evolver: 演进器, constructor: 索引构建器, kv_store: 键值存储,
  fulltext_store: 全文存储, vector_store: 向量存储, entity_store: 实体存储,
  query_parser: 查询解析器, fuser: 融合器, retriever: 检索器, chunker: 分块器,
  index_builder: 索引构建器, message_store: 消息存储, dedup: 去重器,
  feature_extractor: 特征抽取器, discloser: 结果展开器}
stages: {写入与构建: [evolver, extractor, constructor],
  查询与检索: [retriever, query_parser, fuser, reranker, tokenizer],
  模型服务: [llm, embedder], 存储后端: [kv_store, fulltext_store, vector_store, entity_store]}
dependencies: {extractor: [llm, chunker], evolver: [extractor, index_builder, message_store,
  dedup, llm], constructor: [chunker, embedder], query_parser: [tokenizer, embedder,
  feature_extractor, llm], retriever: [query_parser, fuser, reranker, discloser]}
static_edges:
  - [engine, evolver.default, 写入与演进, {}]
  - [engine, constructor.default, 索引构建, {}]
  - [engine, retriever.default, 查询与检索, {}]
  - [retriever.default, temporal, 时序分支, {globals.schema_temporal_enabled: true}]
  - [temporal, fulltext_store.schema_entities, 实体召回, {}]
  - [temporal, vector_store.schema_entities, 实体召回, {}]
  - [evolver.default, fulltext_store.schema_entities, 写入 Schema 实体,
     {evolver.default.target: schema_orchestrating}]
  - [evolver.default, vector_store.schema_entities, 写入 Schema 实体,
     {evolver.default.target: schema_orchestrating}]
  - [constructor.default, kv_store.default, 保存记忆本体, {}]
  - [constructor.default, fulltext_store.default, 构建全文索引, {}]
  - [constructor.default, vector_store.default, 构建向量索引, {globals.vector_enabled: true}]
  - [retriever.default, kv_store.default, 回读记忆本体, {}]
  - [evolver.default, embedder.default, 实体向量化, {evolver.default.target: schema_orchestrating}]
  - [temporal, kv_store.default, 读取时序属性索引, {}]
  - [constructor.default, entity_store.default, 构建实体索引, {globals.entity_enabled: true}]
method_fixed_nodes:
  - [chunker.default, 分块器, 写入与构建, constructor.default]
  - [associator.default, 关联器, 写入与构建, evolver.default]
  - [feature_extractor.default, 检索特征抽取器, 查询与检索, query_parser.default]
  - [dedup.default, 去重器, 写入与构建, evolver.default]
  - [secondary_scorer.default, 次级排序器, 查询与检索, retriever.default]
"""
)


def _node(ident: str, label: str, stage: str, **attrs: Any) -> dict[str, Any]:
    return {"id": ident, "label": label, "stage": stage, "fields": [], **attrs}


def _edge(src: str, dest: str, label: str, when: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"source": src, "dest": dest, "label": label, "when": when or {}}


def _wire_dependency_field(
    ident: str,
    dep: str,
    field: dict[str, Any],
    nodes: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
) -> None:
    comps = _SDK_GRAPH_META["components"]
    comp = ident.split(".", 1)[0]
    dest = f"{'constructor' if dep == 'index_builder' else dep}.{field['default']}"
    cond: dict[str, Any] = {}
    if comp == "query_parser" and dep == "llm":
        dest, field["help"] = "llm.rewrite", "评测装配时绑定到 rewrite 模型实例。"
    elif dep == "reranker":
        cond = {"globals.rerank_enabled": True}
    elif dep == "embedder" and comp == "query_parser":
        cond = {"globals.vector_enabled": True}
    if comp == "extractor" and dep == "chunker":
        field["help"] = "当前两个抽取实现均直接处理消息，此引用保留在 YAML 中。"
    else:
        if dest not in nodes:
            lbl = "改写 LLM" if dest == "llm.rewrite" else comps[dep]
            nodes[dest] = _node(dest, lbl, "内置依赖", builtin=True)
        edges.append(_edge(ident, dest, comps[dep] + "实例", cond))
    field["label"] = comps[dep] + "实例"


def _attach_sdk_spec_field(
    path: str,
    spec: Mapping[str, Any],
    nodes: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
) -> None:
    comp, inst, *parts = path.split(".")
    field = dict(spec)
    ident, section = f"{comp}.{inst}", "实例参数"
    if comp == "globals":
        prefix = inst.split("_", 1)[0]
        if prefix in {"llm", "embedder", "reranker"}:
            ident, section = prefix + ".default", "共享默认值"
        elif inst.startswith("schema_temporal_"):
            ident, section = "temporal", "时序检索"
        elif inst == "rerank_enabled":
            ident, section = "reranker.default", "接入主流程"
        else:
            ident, section = "globals", "流程设置"
    elif parts == ["target"]:
        section = "插件实现"
    elif comp == "retriever" and parts[-1].startswith("schema_temporal_"):
        ident, section = "temporal", "检索参数"
    elif parts[-1] in _SDK_GRAPH_META["dependencies"].get(comp, ()):
        section = "依赖实例"
        _wire_dependency_field(ident, parts[-1], field, nodes, edges)
    elif comp == "fuser":
        is_rrf = parts[-1] == "fusion_rrf_k"
        field["targets"] = (
            ["weighted_rrf"] if is_rrf else ["weighted_rrf", "score_max", "BM25_scored_fuser"]
        )
    elif comp == "extractor" and parts[-1] != "extract_batch_size":
        field["targets"] = ["entity_schema"]
    elif comp == "reranker":
        field["targets"] = ["api"]
    field["section"] = section
    nodes[ident]["fields"].append(field)


def sdk_catalog(*, method: bool = False) -> dict[str, Any]:
    """Build node/edge metadata for the SDK Plugin Flow Canvas."""
    comps, stages = _SDK_GRAPH_META["components"], _SDK_GRAPH_META["stages"]
    nodes: dict[str, dict[str, Any]] = {
        "engine": _node("engine", "记忆引擎", "主流程"),
        "globals": _node("globals", "全局设置", "主流程"),
    }
    edges: list[dict[str, Any]] = []
    for stage, comp_names in stages.items():
        for comp in comp_names:
            for inst in EXAMPLE[comp]:
                ident = f"{comp}.{inst}"
                name = comps[comp] + (" · Schema" if inst == "schema_entities" else "")
                nodes[ident] = _node(ident, name, stage, target=ident + ".target")
    nodes["temporal"] = _node(
        "temporal", "时序检索", "查询与检索", gate="globals.schema_temporal_enabled"
    )
    nodes["reranker.default"]["gate"] = "globals.rerank_enabled"
    for path, spec in SPECS.items():
        _attach_sdk_spec_field(path, spec, nodes, edges)
    edges.extend(_edge(s, d, lb, dict(w)) for s, d, lb, w in _SDK_GRAPH_META["static_edges"])
    if method:
        for ident, (label, stage, parent) in CANVAS_COMPONENTS.items():
            nodes.setdefault(ident, _node(ident, label, stage, fixed=True, advanced=True))
            edges.append(_edge(parent, ident, label))
        for ident, label, stage, parent in _SDK_GRAPH_META["method_fixed_nodes"]:
            nodes.setdefault(ident, _node(ident, label, stage))
            nodes[ident].update(builtin=False, fixed=True, stage=stage)
            if not any(e["source"] == parent and e["dest"] == ident for e in edges):
                edges.append(_edge(parent, ident, label))
        for ident in ("chunker.default", "associator.default"):
            nodes[ident]["target"] = ident + ".target"
    return {
        "example": EXAMPLE,
        "nodes": list(nodes.values()),
        "edges": edges,
        "store_param_targets": STORE_PARAM_TARGETS,
        "yaml": yaml.safe_dump(EXAMPLE, allow_unicode=True, sort_keys=False),
    }


validate = validate_sdk_profile
catalog = sdk_catalog
