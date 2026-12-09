"""Reviewed mem2.0 component parameters and native instance bindings."""
from copy import deepcopy
from pathlib import Path
import re

import yaml

_SOURCE = yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/console_canvas_features.yml").read_text())
COMPONENTS = _SOURCE["components"]
DEPLOYMENT_KEYS = frozenset({"evaluation_mcp_transport", "evaluation_mcp_auth", "evaluation_kv_verify_tls",
                             "evaluation_vector_verify_tls"})
PARAMETERS = {}
for owner, entries in _SOURCE["fields"].items():
    for path, (label, default, *options) in entries.items():
        kind = {bool: "boolean", int: "integer", float: "number", str: "text"}[type(default)]
        field = dict(key=path, owner=owner, label=label, type=kind, default=default, help="")
        if len(options) == 1:
            field.update(type="enum", choices={str(v): str(v) or "不使用" for v in options[0]})
        elif options:
            field.update(min=options[0], max=options[1])
        PARAMETERS[path] = field

TABLES = _SOURCE["tables"]
_NAMED_INSTANCES = {
    "llm": "llm.default", "embedder": "embedder.default", "reranker": "reranker.default",
    "kv_store": "kv_store.default", "fulltext_store": "fulltext_store.default",
    "vector_store": "vector_store.default", "graph_store": "graph_store.default",
    "fs_store": "filesystem", "store_manager": "domain",
}
for namespace, owner in _NAMED_INSTANCES.items():
    table_path = f"globals.evaluation_{namespace}_instances"
    columns = {"name": ["新实例名称", "text"], "source": ["复制自已装配实例", "text"],
               "new_instance": ["每次创建独立实例", "boolean"]}
    if namespace == "llm":
        columns["llm_max_tokens"] = ["输出 Token 上限", "integer"]
    TABLES[table_path] = dict(owner=owner, label="具名实例", index="name", columns=columns)
    path = f"config_source.default.params.values.{namespace}_active"
    PARAMETERS[path] = dict(owner=owner, label="启动时使用的实例名称", type="text", default="default",
                            key=path, help="可以填写上方新建的实例或已装配的实例名称。")

for path, table in TABLES.items():
    PARAMETERS[path] = dict(table, key=path, type="records", default={} if "index" in table else [], help="")

for owner in ("evolver.default", "extractor.default", "constructor.default", "retriever.default", "reranker.default",
              "tokenizer.default", "fuser.default", "query_parser.default", "feature_extractor.default",
              "associator.default", "embedder.default", "llm.default", "kv_store.default",
              "fulltext_store.default", "fulltext_store.schema_entities", "entity_store.default",
              "vector_store.default", "vector_store.schema_entities", "graph_store.default"):
    key = owner + ".new_instance"
    PARAMETERS[key] = dict(key=key, owner=owner, type="boolean", label="每次装配创建独立实例",
                           default=False, help="关闭时由上游按名称共享此实例。")

for owner in ("vector_store.default", "entity_store.default", "fulltext_store.default", "graph_store.default"):
    key = "globals.evaluation_" + owner.split(".")[0] + "_shard_mode"
    PARAMETERS[key] = dict(key=key, owner=owner, label="索引分片模式", type="enum", default="",
                           choices={"": "不使用", "shared": "共享索引", "split": "按分片独立索引"},
                           help="使用分片键值存储的路由和定位记录。")


def method_tree(tree):
    result = deepcopy(tree)
    for key in DEPLOYMENT_KEYS:
        result.get("globals", {}).pop(key, None)
    return result


def split_launch_identity(params, memory):
    """Strip transport and TLS policy from the method, retaining them in the deployment."""
    params = deepcopy(params)
    deployed = {}
    overrides = params.get("canonical_profile", {}).get("overrides", {})
    for entries in (overrides, params.get("memory_overrides", {})):
        for key in DEPLOYMENT_KEYS:
            path = "globals." + key
            if path in entries:
                deployed[key] = entries.pop(path)
    memory = deepcopy(memory)
    tree = memory["memory_api"]
    for key in DEPLOYMENT_KEYS:
        if key in tree.get("globals", {}):
            deployed[key] = tree["globals"].pop(key)
    for namespace in ("kv_store", "vector_store"):
        for instance in tree.get(namespace, {}).values():
            if not isinstance(instance, dict):
                continue
            to_visit = [instance]
            while to_visit:
                spec = to_visit.pop()
                args = spec.get("params", {})
                if spec.get("target") in {"postgres", "pgvector", "opengauss"}:
                    args.pop("ssl_verify", None)
                elif spec.get("target") == "shard_routed":
                    to_visit.extend(s for s in (args.get("inner"), args.get("table_template")) if isinstance(s, dict))
    return params, memory, deployed


def check_environment(fields, env):
    required = set()
    for path in ("kv_store.default.target", "vector_store.default.target", "vector_store.schema_entities.target"):
        target = fields.get(path)
        if target in ("postgres", "pgvector", "opengauss"):
            prefix = "MINI8_OPENGAUSS" if target == "opengauss" else "MINI8_POSTGRES"
            required.add(prefix + "_DSN")
            component = "kv" if path.startswith("kv_") else "vector"
            if fields.get(f"globals.evaluation_{component}_verify_tls", True):
                required.add(prefix + "_CA")
    if fields.get("globals.privacy_enabled"):
        required.add("JIUWEN_PRIVACY_MASTER_KEY")
    if fields.get("globals.evaluation_human_authenticator") == "passkey":
        required.update(("MINI8_PASSKEY_RP_ID", "MINI8_PASSKEY_ORIGIN"))
    if fields.get("globals.evaluation_experience_workflow"):
        required.add("MINI8_EXPERIENCE_AUTHOR_KEY")
    if fields.get("globals.evaluation_video_workflow"):
        required.update(("DASHSCOPE_ASR_API_KEY", "DASHSCOPE_ASR_BASE_URL"))
        required.update(f"MINI8_VIDEO_{role}_{key}" for role in ("TEXT", "VISION") for key in ("MODEL", "BASE_URL", "API_KEY"))
    missing = sorted(k for k in required if not env.get(k))
    if missing:
        raise ValueError("当前执行环境缺少所选组件的运行绑定：" + "、".join(missing))


def validate_records(path, value):
    table = TABLES[path]
    indexed = "index" in table
    if not isinstance(value, dict if indexed else list) or len(value) > 128:
        raise ValueError(f"{path} 的规则集合格式或数量无效")
    for name, row in (value.items() if indexed else enumerate(value)):
        if indexed and (not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,100}", name) or name in ("constructor", "__proto__", "prototype")):
            raise ValueError(f"{path} 包含非法规则名称")
        if table.get("scalar"):
            row = {table["scalar"]: row}
        if not isinstance(row, dict):
            raise ValueError(f"{path} 的每一行必须是对象")
        leaves = {}
        for key, val in row.items():
            if isinstance(val, dict):
                leaves.update({f"{key}.{sub}": v for sub, v in val.items()})
            else:
                leaves[key] = val
        for key, val in leaves.items():
            column = table["columns"].get(key)
            if not column or key == table.get("index"):
                raise ValueError(f"{path} 包含未知列 {key}")
            kind = column[1]
            if isinstance(kind, list):
                ok = val in kind
            elif kind == "boolean":
                ok = type(val) is bool
            elif kind == "integer":
                ok = type(val) is int and 0 <= val <= 100000
            elif kind == "temperature":
                ok = type(val) in (int, float) and 0 <= val <= 2
            elif kind == "probability":
                ok = isinstance(val, (str, float, int)) and not isinstance(val, bool) and bool(re.fullmatch(r"(?:0(?:\.\d+)?|1(?:\.0+)?)", str(val)))
            elif kind == "decisions":
                ok = isinstance(val, list) and bool(val) and all(v in ("add", "update", "supersede", "noop") for v in val)
            elif kind == "strings":
                ok = isinstance(val, list) and len(val) <= 128 and all(isinstance(s, str) and len(s) <= 512 and "${" not in s for s in val)
            else:
                ok = isinstance(val, str) and len(val) <= 512 and "${" not in val
            if not ok:
                raise ValueError(f"{path}.{key} 的值无效")
    if path.endswith("memory_classes") and value and sum(r.get("fallback") is True for r in value) != 1:
        raise ValueError("归属路由必须恰有一个兜底类别")
    if path.endswith("memory_classes"):
        for row in value:
            if not row.get("name") or (not row.get("record_only") and not row.get("no_fallback")
                    and (not row.get("owner") or "{" + row["owner"] + "}" not in row.get("space_template", ""))):
                raise ValueError("归属类别需要名称，独立空间的模板必须引用归属维度，例如 user-{user}")
    if path == "privacy.default.params.levels" and any(not r.get("name") or "rank" not in r for r in value):
        raise ValueError("隐私规则 · 每个敏感级别需要名称和顺序")
    if path == "privacy.default.params.rules" and any(not (r.get("keywords") or r.get("patterns")) for r in value):
        raise ValueError("隐私规则 · 每条检测规则需要匹配词或正则表达式")
    if path == "continuity.default.params.relation_types":
        for name, row in value.items():
            if "direction" in row or "symmetric" in row:
                if row.get("symmetric", False) != (row.get("direction", "forward") == "both"):
                    raise ValueError(f"任务接续 · 对称关系 {name} 的方向必须为 both")
    if path == "globals.evaluation_llm_role_settings" and any(not row or row.get("llm_max_tokens", 1) < 1 for row in value.values()):
        raise ValueError("分角色冻结模型参数 · 每个实例需要有效的参数，输出上限必须大于 0")
    if path.endswith("_instances"):
        for name, row in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", row.get("source", "")):
                raise ValueError(f"{path} 需要有效的新实例名和来源实例名")
            if "llm_max_tokens" in row and row["llm_max_tokens"] < 1:
                raise ValueError("LLM 具名实例的输出 Token 上限必须大于 0")


def validate_pipeline_references(memory, configured):
    """Check references against the final named instances, including workflow-provided instances."""
    from jiuwen_memory.config.defaults import default_config_dict

    defaults = default_config_dict()
    spec = memory.get("engine", {}).get("default", {})
    engine = spec.get("params", {}) if isinstance(spec, dict) else {}
    pipeline_key = "engine.default.params.retrieval_pipelines"
    pipelines = engine.get("retrieval_pipelines", {"default": "default"})
    if pipeline_key in configured:
        for name, row in pipelines.items():
            retriever = row.get("retriever")
            if not retriever or (retriever not in memory.get("retriever", {}) and retriever not in defaults.get("retriever", {})):
                raise ValueError(f"{pipeline_key}.{name}.retriever 引用了未装配的检索器 {retriever or '（空）'}")
            for field in ("memory_types", "exclude_memory_types"):
                if field in row and (not row[field] or any(not s.strip() or s != s.strip() for s in row[field])):
                    raise ValueError(f"{pipeline_key}.{name}.{field} 需要有效的记忆类型")
            if set(row.get("memory_types", [])) & set(row.get("exclude_memory_types", [])):
                raise ValueError(f"{pipeline_key}.{name} 的包含类型和排除类型重叠")
    requested = memory.get("globals", {}).get("evaluation_retrieval_pipeline")
    if requested and requested not in pipelines:
        raise ValueError(f"globals.evaluation_retrieval_pipeline 引用了未装配的流程 {requested}")

    for namespace in _NAMED_INSTANCES:
        active_key = f"config_source.default.params.values.{namespace}_active"
        name = configured.get(active_key, "default")
        if name == "default":
            continue
        for key, value in configured.items():
            if not key.startswith(f"{namespace}.default."):
                continue
            actual = memory
            for part in key.split("."):
                actual = actual.get(part) if isinstance(actual, dict) else None
            if key == "embedder.default.target" and value == "openai" and actual == "evaluation_embedding":
                continue
            if actual != value:
                raise ValueError(f"{key} 与 {active_key} 指定的实例 {name} 冲突")

    mode_key = "engine.default.params.mode_evolvers"
    if mode_key in configured:
        domains = {"default"} | set(memory.get("store_manager", {}).get("default", {}).get("params", {}).get("domain_stores", {}))
        allowed_modes = TABLES[mode_key]["columns"]["mode"][1]
        for mode, row in configured[mode_key].items():
            if mode not in allowed_modes:
                raise ValueError(f"{mode_key}.{mode} 不是有效的演进模式")
            for field in ("evolver", "retriever"):
                if field == "retriever" and field not in row:
                    continue
                name = row.get(field, "")
                if name not in memory.get(field, {}) and name not in defaults.get(field, {}):
                    raise ValueError(f"{mode_key}.{mode}.{field} 引用了未装配的实例 {name or '（空）'}")
            if "domain_store" in row and row["domain_store"] not in domains:
                raise ValueError(f"{mode_key}.{mode}.domain_store 引用了未装配的存储域 {row['domain_store']}")

_POLICIES = {
    "hierarchy_enabled": "hierarchy.enabled", "hierarchy_auto_derive": "hierarchy.auto_derive",
    "scope_require_space": "scope.require_space", "space_auto_create_fallback": "space.auto_create_fallback",
    "expired_active_target": "lifecycle.expired_active.target", "superseded_target": "lifecycle.superseded.target",
}
_STAGES = {"time_span_merger": "TimeSpanMerger", "scene_segmenter": "SceneSegmenter", "event_builder": "EventBuilder"}

# Parameters read by the selectable storage factories. Other namespaces may use the same names.
_SQL_VECTOR = ("pgvector", "opengauss")
STORE_PARAM_TARGETS = {
    "vector_store": {
        **dict.fromkeys(("uri", "host", "port", "token", "collection", "consistency_level",
                         "scope_field_max_length", "id_max_length", "load_timeout"), ("milvus",)),
        **dict.fromkeys(("dsn", "table", "schema", "index_type", "hnsw_m", "hnsw_ef_construction",
                         "ef_search", "max_scan_tuples", "pool_min_size", "pool_max_size", "connect_timeout",
                         "application_name", "auto_create_schema", "create_metadata_index"), _SQL_VECTOR),
        "create_extension": ("pgvector",), "pool_timeout": ("opengauss",),
    },
    "kv_store": {
        **dict.fromkeys(("url", "host", "port", "db", "password", "space_query_index", "space_query_batch_size"), ("redis",)),
        **dict.fromkeys(("db_path", "fixed_path"), ("sqlite",)),
        **dict.fromkeys(("dsn", "table", "schema", "pool_min_size", "pool_max_size", "connect_timeout",
                         "application_name", "auto_create_schema"), ("postgres",)),
        **dict.fromkeys(("resolver", "placement_store", "table_template", "passthrough", "relocate_on_update"), ("shard_routed",)),
        **dict.fromkeys(("ssl_ca_cert", "ssl_verify"), ("postgres", "redis")),
    },
}


def prune_storage_params(namespace, instance):
    targets = STORE_PARAM_TARGETS[namespace]
    target = instance.get("target")
    if not any(target in options for options in targets.values()):
        return
    params = instance.get("params", {})
    for key in params.keys() & targets.keys():
        if target not in targets[key]:
            del params[key]


for path, field in PARAMETERS.items():
    if path.startswith("associator.default.params."):
        field["targets"] = ["llm"]
    elif path.startswith("extractor.default.params."):
        field["targets"] = ["agent_llm", "team_llm"] if path.endswith("extractor_language") else ["entity_schema"]
    elif path.startswith("evolver.default.params.schema_") or path in {
        "globals.schema_entity_resolution_enabled", "globals.schema_entity_merge_decision_enabled",
        "globals.use_property_merge", "evolver.default.params.conflict_consolidate_min_cluster_size"
    }:
        field["targets"] = ["schema_orchestrating"]
    elif "tokenizer_jieba_" in path:
        field["targets"] = ["jieba"]
    elif "embedder_bge_" in path:
        field["targets"] = ["bge_m3"]
    elif "reranker_bge_" in path:
        field["targets"] = ["bge_reranker"]
    elif path == "reranker.default.params.enable_resolve":
        field["targets"] = ["llm"]
    elif path in ("globals.evaluation_kv_verify_tls", "kv_store.default.params.auto_create_schema"):
        field["targets"] = ["postgres"]
    elif path.endswith("params.fixed_path"):
        field["targets"] = ["sqlite"]
    elif path.endswith("params.relocate_on_update"):
        field["targets"] = ["shard_routed"]
    elif path.endswith("params.create_extension"):
        field["targets"] = ["pgvector"]
    elif path == "globals.evaluation_vector_verify_tls" or path.startswith("vector_store.default.params.create_") or path == "vector_store.default.params.auto_create_schema":
        field["targets"] = ["pgvector", "opengauss"]
    elif "feature_extractor_hanlp_" in path:
        field["targets"] = ["hanlp"]
    elif "feature_extractor_spacy_" in path:
        field["targets"] = ["spacy"]
_INSTANCES = {
    "privacy.default": {"target": "regex"},
    "router.default": {"target": "llm", "params": {"llm": "default"}},
    "continuity.default": {"target": "local", "params": {"mode": "continuity"}},
    "hierarchy_composer.default": {"target": "default", "params": {"llm": "default"}},
    "abstractor.skill": {"target": "skill", "params": {"llm": "default", "embedder": "default"}},
    "pipeline.default": {"target": "metadata"},
    "fs_store.default": {"target": "local", "params": {"root": "${MINI8_COMPONENT_STORE_ROOT}/files"}},
    "associator.default": {"target": "llm", "params": {"llm": "default"}},
    "feature_extractor.default": {"target": "keyword", "params": {"tokenizer": "default"}},
}


def _merge(original, patch):
    if not isinstance(original, dict) or not isinstance(patch, dict):
        return deepcopy(patch)
    return {**deepcopy(original), **{k: _merge(original.get(k), v) for k, v in patch.items()}}


def shard_names(value):
    names = [s.strip() for s in value.split(",")]
    if not 1 <= len(names) <= 16 or len(set(names)) != len(names) or not all(
            re.fullmatch(r"[a-z][a-z0-9_]{0,20}", s) for s in names):
        raise ValueError("分片名称必须唯一，使用小写字母、数字和下划线，最多 16 个")
    return names


def _bind_shards(memory, root):
    g = memory["globals"]
    names = shard_names(g.get("evaluation_shards", "main,history"))
    resolver = memory.setdefault("shard_resolver", {}).setdefault("default", {})
    resolver.update(target="rule_based")
    resolver.setdefault("params", {}).update(shards=names, default_shard=names[0],
                                             rules=[{"shard_from": "system_metadata.shard"}])
    def sqlite(name):
        return {"target": "sqlite", "params": {"db_path": root + "/" + name + ".sqlite", "fixed_path": True}}
    kv = memory["kv_store"]["default"].setdefault("params", {})
    kv.update(resolver="default", passthrough=sqlite("passthrough"), placement_store=sqlite("placement"),
              table_template=sqlite("kv_{shard}"))
    for namespace in ("vector_store", "fulltext_store", "entity_store", "graph_store"):
        mode = g.get(f"evaluation_{namespace}_shard_mode")
        if not mode:
            continue
        stores = memory.setdefault(namespace, {})
        instance = deepcopy(stores.get("default") or {"target": "memory"})
        params = dict(mode=mode, resolver="default", locator="default")
        if mode == "shared":
            params["inner"] = instance
        elif namespace == "graph_store":
            for name in names:
                memory["kv_store"]["graph_" + name] = sqlite("graph_" + name)
            params["stores"] = {s: {"target": "kv", "params": {"kv_store": "graph_" + s}} for s in names}
        else:
            storage = instance.setdefault("params", {})
            identity = next((k for k in ("table", "index", "collection") if k in storage and
                             (k != "table" or instance["target"] in ("pgvector", "opengauss"))), None)
            if not identity:
                raise ValueError(f"{namespace} 缺少物理索引或集合名称")
            storage[identity] += "_{shard}"
            params["table_template"] = instance
        stores["default"] = {"target": "shard_routed", "params": params}


def _bind_workflows(memory, sut, root):
    g = memory["globals"]
    if not (g.get("evaluation_video_workflow") or g.get("evaluation_experience_workflow")):
        return
    if sut is None:
        raise ValueError("经验和视频流程需要指定被测代码目录")
    examples = Path(sut) / "examples"
    if g.get("evaluation_experience_workflow"):
        native = yaml.safe_load((examples / "config_experience.yml").read_text())
        for name in ("evolver", "extractor", "abstractor", "dedup", "appraiser", "curator", "retriever"):
            memory[name] = _merge(native[name], memory.get(name, {}))
        appraisal = memory["appraiser"]["experience"]["params"]
        appraisal.update(author_key="${MINI8_EXPERIENCE_AUTHOR_KEY}")
        appraisal.pop("external_thresholds", None)
        memory["scheduler"] = {"default": {"target": "async_timer"}}
        memory["pipeline"] = _merge(native["pipeline"], memory.get("pipeline", {}))
        engine = memory["engine"]["default"]
        engine["params"] = _merge(native["engine"]["default"]["params"], engine["params"])
        g["experience"] = _merge({"default_space": "own", "skill": False}, g.get("experience", {}))
    if g.get("evaluation_video_workflow"):
        native = yaml.safe_load((examples / "config_multimodal.yml").read_text())["memory_api"]
        for name in ("asr", "normalizer", "evolver", "retriever", "extractor", "llm"):
            memory[name] = _merge(native[name], memory.get(name, {}))
        memory["asr"]["video"]["params"]["asr_api_key"] = "${DASHSCOPE_ASR_API_KEY}"
        for name, prefix in (("video_text", "TEXT"), ("video_vision", "VISION")):
            params = memory["llm"][name]["params"]
            for field in ("model", "base_url", "api_key"):
                params["llm_" + field] = "${MINI8_VIDEO_" + prefix + "_" + field.upper() + "}"
        route = memory["normalizer"]["default"]["params"]["routes"]["video"]["params"]
        route.update(asr_chunk_seconds=g.get("evaluation_video_chunk_seconds", 600), temp_root=root + "/video-work",
                     local_media_roots=[{"scope": {"org": "${MINI8_MEDIA_ORG}", "user": "${MINI8_MEDIA_USER}"},
                                         "root": root + "/media"}])
        memory["retriever"]["multimodal"]["params"].update(clip_top_k=g.get("evaluation_video_clip_top_k", 10),
                                                            event_top_k=g.get("evaluation_video_event_top_k", 10))
        memory["pipeline"] = _merge(native["pipeline"], memory.get("pipeline", {}))
        memory["engine"]["default"]["params"]["pipeline"] = "default"


def bind_native(memory, base, configured, sut=None):
    """SUT replaces whole named instances. Overlay only edited options on the selected instance."""
    paths = set(configured) & PARAMETERS.keys()
    kv = memory.get("kv_store", {}).get("default", {})
    vectors = memory.get("vector_store", {})
    for namespace in STORE_PARAM_TARGETS:
        for instance in memory.get(namespace, {}).values():
            if isinstance(instance, dict):
                prune_storage_params(namespace, instance)
    sql_vectors = {name: obj for name, obj in vectors.items()
                   if isinstance(obj, dict) and obj.get("target") in ("pgvector", "opengauss")}
    if not paths and not sql_vectors and kv.get("target") not in ("sqlite", "postgres", "shard_routed") and memory.get("reranker", {}).get("default", {}).get("target") != "llm":
        return
    from jiuwen_memory.config.defaults import default_config_dict
    from jiuwen_memory.common.errors import ValidationError as NativeValidationError

    defaults = default_config_dict()
    g = memory["globals"]
    if "hierarchy_composer" in memory:
        memory["evolver"]["default"]["params"]["hierarchy_composer"] = "default"
    if any(path.startswith("associator.default.") for path in paths):
        # Without a reference the evolver constructs an anonymous keyword associator.
        memory["evolver"]["default"].setdefault("params", {}).setdefault("associator", "default")
    root = "${MINI8_COMPONENT_STORE_ROOT}"
    if kv.get("target") == "sqlite":
        kv.setdefault("params", {}).update(db_path=root + "/memory.sqlite")
    if kv.get("target") == "postgres":
        kv.setdefault("params", {}).update(dsn="${MINI8_POSTGRES_DSN}", table="${ES_FULLTEXT_INDEX}_kv",
                                          ssl_verify=g.get("evaluation_kv_verify_tls", True), ssl_ca_cert="${MINI8_POSTGRES_CA:-}")
    for name, instance in sql_vectors.items():
        gauss = instance["target"] == "opengauss"
        instance.setdefault("params", {}).update(dsn="${MINI8_OPENGAUSS_DSN}" if gauss else "${MINI8_POSTGRES_DSN}",
                                  table="${ES_FULLTEXT_INDEX}_" + name,
                                  ssl_verify=g.get("evaluation_vector_verify_tls", True),
                                  ssl_ca_cert="${MINI8_OPENGAUSS_CA:-}" if gauss else "${MINI8_POSTGRES_CA:-}")
    graph = memory.get("graph_store", {}).get("default", {})
    if graph.get("target") == "nano_graphrag":
        graph.setdefault("params", {})["working_dir"] = root + "/graph"
    elif graph.get("target") == "kv":
        graph.setdefault("params", {})["kv_store"] = "default"
    if memory.get("reranker", {}).get("default", {}).get("target") == "llm":
        memory["reranker"]["default"].setdefault("params", {})["llm"] = "default"
    if g.get("write_document"):
        memory["markdown_store"] = {"default": {"target": "local", "params": {"root": root + "/markdown"}}}
        shadow = {"db_path": root + "/shadow.sqlite", "tokenizer": "default"}
        if g.get("vector_enabled"):
            shadow["embedder"] = "default"
        memory["shadow_index"] = {"default": {"target": "sqlite", "params": shadow}}
        memory["constructor"]["default"] = {"target": "document"}
    if g.get("privacy_enabled"):
        memory.setdefault("privacy", {}).setdefault("default", {}).setdefault("target", "regex")
        privacy_params = memory["privacy"]["default"].setdefault("params", {})
        privacy_params["privacy_store"] = "private"
        memory["privacy_store"] = {"private": {"target": "encrypted", "params": {"cryptography": "privacy",
            "raw_privacy_store": {"target": "kv", "params": {"kv_store": {"target": "sqlite",
                "params": {"db_path": "${MINI8_COMPONENT_STORE_ROOT}/private.sqlite", "fixed_path": True}}}}}}}
        memory["cryptography"] = {"privacy": {"target": "local", "params": {"key_provider": "privacy"}}}
        memory["key_provider"] = {"privacy": {"target": "local", "params": {"key_env": "JIUWEN_PRIVACY_MASTER_KEY"}}}
    elif "privacy" in memory:
        # Native assembly otherwise infers enabled=True from any declared privacy instance.
        g["privacy_enabled"] = False
    if g.get("evaluation_human_authenticator") == "passkey":
        memory["human_authenticator"] = {"default": {"target": "passkey", "params": {
            "rp_id": "${MINI8_PASSKEY_RP_ID}", "origin": "${MINI8_PASSKEY_ORIGIN}",
            "credential_path": root + "/passkeys.sqlite"}}}
    annotator = memory.get("evolver", {}).get("default", {}).get("params", {}).get("layer_annotator")
    if annotator:
        memory["layer_annotator"] = {annotator: {"target": annotator, "params": {"llm": "default"}}}
        if "evaluation_layer_annotator_threshold" in g:
            memory["layer_annotator"][annotator]["params"]["layer_annotator_threshold"] = g["evaluation_layer_annotator_threshold"]
    if "policies" in g:
        from jiuwen_memory.control.policy_impl.dict_policy_manager import _DEFAULT_POLICIES

        policies = dict(_DEFAULT_POLICIES)
        for key, value in g["policies"].items():
            policies[_POLICIES.get(key, key)] = str(value).lower() if isinstance(value, bool) else value
        g["policies"] = policies
    if "hierarchy_profiles" in g:
        stages = g["hierarchy_profiles"]["time"]["stage_options"]
        g["hierarchy_profiles"]["time"]["stage_options"] = {_STAGES.get(k, k): v for k, v in stages.items()}
        g["hierarchy_profiles"] = _merge(defaults["globals"]["hierarchy_profiles"], g["hierarchy_profiles"])
    for namespace, name in {tuple(key.split(".")[:2]) for key in paths if not key.startswith("globals.")}:
        native = defaults.get(namespace, {}).get(name) or _INSTANCES.get(f"{namespace}.{name}", {})
        ref = base.get(namespace, {}).get(name) or native
        if isinstance(ref, str):
            ref = {"target": ref}
        instance = memory[namespace][name]
        if instance.get("target", ref.get("target")) == ref.get("target"):
            memory[namespace][name] = _merge(ref, instance)
    params = memory.get("continuity", {}).get("default", {}).get("params", {})
    if any(params.get(k) for k in ("relation_types", "relation_associator", "conflict_resolver")):
        if configured.get("continuity.default.params.mode") == "continuity":
            raise ValueError("任务接续 · 证据关系和冲突处理需要角色模式")
        params["mode"] = "role"
        if relations := params.get("relation_types"):
            from jiuwen_memory.common.relations.catalog import RelationCatalog

            builtins = RelationCatalog().types
            for name, row in relations.items():
                if name not in builtins:
                    row.setdefault("display_name", name)
                    row.setdefault("description", "")
            try:
                RelationCatalog(relations)
            except NativeValidationError as error:
                raise ValueError(f"continuity.default.params.relation_types · {error}") from error
    if params.get("relation_associator") == "evidence":
        memory.setdefault("associator", {})["evidence"] = {"target": "evidence_llm", "params": {"llm": "default"}}
    if resolver := params.get("conflict_resolver"):
        memory.setdefault("conflict_resolver", {})[resolver] = {"target": resolver, "params": {"llm": "default"}}
    if params.get("mode") == "role":
        memory.setdefault("graph_store", {})["evidence"] = {"target": "kv", "params": {"kv_store": "default"}}
        memory.setdefault("constructor", {})["evidence"] = {"target": "evidence_graph", "params": {"graph_store": "evidence"}}
        memory["role_view"] = {"default": {"target": "bounded"}}
        params.update(graph_store="evidence", relation_index_builder="evidence", role_view="default")
    if kv.get("target") == "shard_routed":
        _bind_shards(memory, root)
    _bind_workflows(memory, sut, root)
    if "router" in memory or g.get("evaluation_route_coordinates"):
        from jiuwen_memory.construction.router import parse_route_table

        route = memory.setdefault("router", {}).setdefault("default", {"target": "llm", "params": {"llm": "default"}})
        params = route.setdefault("params", {})
        if "evaluation_route_coordinates" in g:
            params["coord_entities"] = [s.strip() for s in g["evaluation_route_coordinates"].split(",") if s.strip()]
        try:
            parse_route_table(params)
        except NativeValidationError as error:
            raise ValueError(f"router.default.params.memory_classes · {error}") from error
    for namespace in _NAMED_INSTANCES:
        aliases = g.get(f"evaluation_{namespace}_instances", {})
        if not aliases:
            continue
        instances = memory.setdefault(namespace, {})
        originals = {**defaults.get(namespace, {}), **instances}
        for alias, row in aliases.items():
            if alias in originals or row["source"] not in originals:
                raise ValueError(f"globals.evaluation_{namespace}_instances · {alias} 的名称已存在或来源实例 {row['source']} 未装配")
            instance = deepcopy(originals[row["source"]])
            if isinstance(instance, str):
                instance = {"target": instance}
            if "new_instance" in row:
                instance["new_instance"] = row["new_instance"]
            if "llm_max_tokens" in row:
                instance.setdefault("params", {})["llm_max_tokens"] = row["llm_max_tokens"]
            instances[alias] = instance
    for name, settings in g.get("evaluation_llm_role_settings", {}).items():
        instance = memory.get("llm", {}).get(name)
        if not isinstance(instance, dict) or instance.get("target") != "evaluation_llm":
            raise ValueError(f"LLM · {name} 需要是已装配的评测模型实例")
        params = instance.setdefault("params", {})
        params.update(settings)
        if "llm_max_tokens" in settings:
            params["llm_token_limit_enabled"] = True
    if "config_source" in memory:
        source = memory["config_source"]["default"]
        source.setdefault("target", "dict")
        values = source.setdefault("params", {}).setdefault("values", {})
        for namespace in _NAMED_INSTANCES:
            key = namespace + "_active"
            if key not in values:
                continue
            name = values.pop(key)
            instances = memory.setdefault(namespace, {})
            active = instances.get(name) or defaults.get(namespace, {}).get(name)
            if not active:
                raise ValueError(f"config_source.default.params.values.{key} · 启动实例 {name} 尚未装配")
            instances["default"] = deepcopy(active)
            values[namespace + ".active"] = name
