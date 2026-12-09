"""Portable SDK documents, immutable content files and per-target launch snapshots."""
from __future__ import annotations

from copy import deepcopy
import json
from functools import lru_cache
from pathlib import Path
import re

import yaml

from ..storage.profile_yaml import digest, dump, freeze, load, read_snapshot, store, write_once
from . import canonical_method_profile as methods
from . import console_sdk_profile as sdk
from .memory_overrides import DEFAULT_ENGINE, ENGINES

_RESERVED = {"__proto__", "prototype"}
_SECRET = re.compile(r"(?:^|_)(?:api_key|password|secret|access_token|auth_token|key_hex|key_b64)$", re.I)


def method_digest(doc):
    def semantic(value, path=""):
        if isinstance(value, list):
            return [semantic(item, path) for item in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            child = f"{path}.{key}" if path else key
            if (child == "globals.log_level" or child.endswith(methods.FORBIDDEN_OVERRIDE_SUFFIXES)
                    or _SECRET.search(key) or child.removeprefix("globals.") in sdk.canvas_features.DEPLOYMENT_KEYS):
                continue
            result[key] = semantic(item, child)
        return result
    values = semantic(doc)
    return digest(json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())


def validate(doc, subject="agent_memory"):
    if not isinstance(doc, dict) or not doc:
        raise ValueError("原生配置需要非空 YAML 映射")
    def check(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str) or any(part in _RESERVED for part in key.split(".")):
                    raise ValueError("原生配置包含非法参数名")
                if _SECRET.search(key) and item not in (None, "", "no-auth") and not (
                    isinstance(item, str) and re.fullmatch(r"\$\{[A-Za-z_][A-Za-z_0-9]*(?::-)?\}", item)
                ):
                    raise ValueError(f"{key} 请使用环境变量引用")
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif not isinstance(value, (str, bool, int, float, type(None))):
            raise ValueError("原生配置包含不支持的数据类型")
    check(doc)
    if subject == "agent_memory":
        for key, section in doc.items():
            if key in {"memory_api", "method", "subject_id", "cutoff", "cutoffs", "daily_routine"} or not isinstance(section, dict):
                raise ValueError(f"{key} 不是原生 SDK 配置段")
            if key not in {"globals", "prompts"} and any(not isinstance(v, (dict, str)) for v in section.values()):
                raise ValueError(f"{key} 需要具名组件实例")
        from jiuwen_memory.config import Config
        from jiuwen_memory.common.errors import ValidationError
        try:
            Config.from_dict(doc).context()
        except (ValueError, TypeError, ValidationError) as error:
            raise ValueError(f"无效的原生配置：{error}") from error
    return doc


@lru_cache(maxsize=1)
def _evaluation_defaults():
    return yaml.safe_load((Path(__file__).resolve().parents[1] /
                           "configs/longmemeval_0804.yml").read_bytes())["memory_api"]


def from_method(method, sut=None):
    legacy_sdk = method.get("sdk_profile")
    base = deepcopy(legacy_sdk or sdk.EXAMPLE)
    if "base_preset" not in method:
        method = methods.migrate_legacy_method_to_canonical(method)
    # Optional instances use the same role defaults as the evaluation adapter.
    evaluation = _evaluation_defaults()
    for path in method.get("overrides", {}):
        parts = path.split(".")
        if len(parts) < 3 or parts[0] == "globals":
            continue
        namespace, name = parts[:2]
        reference = evaluation.get(namespace, {}).get(name)
        if reference and name not in base.get(namespace, {}):
            base.setdefault(namespace, {})[name] = deepcopy(reference)
            role = reference.get("params", {}).get("llm") if isinstance(reference, dict) else None
            if role and role != "default":
                base["llm"].setdefault(role, deepcopy(base["llm"]["default"]))
    try:
        doc = methods.compile_canonical_to_memory_api(base, method, sut=sut)["memory_api"]
    except FileNotFoundError as error:
        raise ValueError(f"被测源码缺少装配文件 {Path(error.filename).name}") from error
    complete_instances(doc)
    if not legacy_sdk and "globals.embedder_dim" not in method.get("overrides", {}):
        doc["globals"]["embedder_dim"] = "${AML_EMBED_DIM:-1024}"
    for name, spec in doc.get("vector_store", {}).items():
        if not legacy_sdk and isinstance(spec, dict) and "dim" in spec.get("params", {}) and (
            f"vector_store.{name}.params.dim" not in method.get("overrides", {})
        ):
            spec["params"]["dim"] = "${AML_EMBED_DIM:-1024}"
    return doc


def complete_instances(doc):
    """Export the native implementations behind evaluator adapters and implicit instances."""
    from jiuwen_memory.config.defaults import default_config_dict
    defaults = default_config_dict()
    providers = {"llm": ("evaluation_llm", "openai"), "embedder": ("evaluation_embedding", "openai"),
                 "evolver": ("orchestrating_evaluation", "orchestrating")}
    for namespace, instances in doc.items():
        if namespace in {"globals", "prompts"}:
            continue
        for name, spec in instances.items():
            if isinstance(spec, dict) and "target" not in spec:
                reference = defaults.get(namespace, {}).get(name) or {}
                spec["target"] = reference if isinstance(reference, str) else reference.get("target", name)
            if namespace in providers and isinstance(spec, dict):
                adapter, provider = providers[namespace]
                if spec.get("target") == adapter:
                    spec["target"] = provider


def canvas_method(doc, access_mode="sdk"):
    """Project supported canvas switches. Unmapped instances stay in the native document."""
    flat = methods._flatten_leaf_map(doc)
    for namespace, section in doc.items():
        if namespace in {"globals", "prompts"}:
            continue
        for name, spec in section.items():
            if isinstance(spec, str):
                flat[f"{namespace}.{name}.target"] = spec
    for name, key in sdk.canvas_features._POLICIES.items():
        value = (doc.get("globals", {}).get("policies") or {}).get(key)
        if value is not None:
            flat["globals.policies." + name] = (value == "true" if value in ("true", "false") else value)
    for alias, stage in sdk.canvas_features._STAGES.items():
        prefix = "globals.hierarchy_profiles.time.stage_options."
        for path, value in list(flat.items()):
            if path.startswith(prefix + stage + "."):
                flat[prefix + alias + path[len(prefix + stage):]] = value
    if flat.get("evolver.default.target") == "orchestrating":
        flat["evolver.default.target"] = "orchestrating_evaluation"
    engine = flat.get("engine.default.target", DEFAULT_ENGINE)
    if engine not in ENGINES:
        engine = DEFAULT_ENGINE
    allowed = set(methods._flatten_leaf_map(methods.BASE_METHOD_DEFAULTS)) | sdk.OPTIONAL.keys() | methods.PARAMETERS.keys()
    allowed.update(k for k in sdk.BASE if k.endswith(".target") and k != "llm.default.target")
    tree = {}
    for key, value in flat.items():
        if key not in allowed or methods._is_forbidden_override_key(key):
            continue
        if (flat.get("globals.evaluation_experience_workflow") and engine != "cloud" and
            key in {"engine.default.params.message_type_key", "engine.default.params.default_message_type",
                    "engine.default.params.default_pipeline_name"}):
            continue  # The experience template includes Cloud routing defaults for other engines too.
        try:
            methods._validate_override_entry(key, value)
        except ValueError:
            continue  # Native instance names and environment references can exceed the catalog.
        methods._set_dotted(tree, key, value)
    return methods.canonical_from_full_yaml(dump(tree), engine=engine, access_mode=access_mode)["canonical"]


def with_canvas_changes(doc, before, after, sut=None):
    if before == after:
        return deepcopy(doc)
    old = from_method(before, sut)
    new = from_method(after, sut)
    def patch(current, left, right, path=()):
        if left == right:
            return current
        if left is None and isinstance(right, dict) and isinstance(current, dict):
            left = {}
        if not all(isinstance(v, dict) for v in (current, left, right)):
            return deepcopy(right)
        for key in left.keys() - right.keys():
            current.pop(key, None)
        for key, value in right.items():
            if key not in left or value != left[key]:
                current[key] = patch(current.get(key), left.get(key), value, (*path, key))
        if len(path) == 2 and path[0] in sdk.canvas_features.STORE_PARAM_TARGETS and left.get("target") != right.get("target"):
            current["params"] = {**deepcopy(right.get("params", {})), **current.get("params", {})}
            sdk.canvas_features.prune_storage_params(path[0], current)
        return current
    return patch(deepcopy(doc), old, new)


def target_snapshot(target, folder, fallback, *, copy_from=None):
    """Recover the same reference across prepare/run, or freeze a direct suite target."""
    ref = target.profile_metadata.get("config_snapshot")
    spec_path = folder / "run-spec.json"
    previous = None
    if spec_path.is_file():
        group = json.loads(spec_path.read_text()).get("config_group", {})
        previous = (group.get("profile_metadata") or {}).get("config_snapshot")
    if ref and previous and ref != previous:
        raise ValueError("启动快照与已准备的任务不一致")
    ref = ref or previous
    if ref:
        try:
            data = read_snapshot(folder, ref)
        except FileNotFoundError:
            if copy_from is None:
                raise
            data = read_snapshot(copy_from, ref)
            write_once(folder / ref["file"], data)
        return ref, validate(methods.parse_config_yaml(data.decode()), target.subject_id)
    doc = deepcopy(fallback)
    if target.subject_id == "agent_memory":
        complete_instances(doc)
    validate(doc, target.subject_id)
    name = target.profile_metadata.get("system_profile_name") or target.config_group
    return freeze(folder, name, doc), doc


def bind_for_evaluation(document, prepared, sut):
    """Use frozen method instances and bind the evaluator's model transport and allocated stores."""
    memory = deepcopy(document)
    globals_ = memory.setdefault("globals", {})
    for key, value in prepared["globals"].items():
        if key.startswith(("construction_llm_", "qa_llm_", "query_rewrite_llm_", "embedding_", "empty_output_")):
            globals_[key] = deepcopy(value)
        elif key.startswith(("llm_", "embedder_", "reranker_")) and (
            key not in globals_ or globals_[key] is None or "${" in str(globals_[key])
            or key.endswith(("_base_url", "_api_key"))
        ):
            globals_[key] = deepcopy(value)
    globals_.setdefault("add_infer", prepared["globals"].get("add_infer", False))
    orig_llm_names = set((document.get("llm") or {}).keys())
    orig_default_llm = (document.get("llm") or {}).get("default")
    default_doc_llm_params = (
        deepcopy(orig_default_llm["params"])
        if isinstance(orig_default_llm, dict) and isinstance(orig_default_llm.get("params"), dict)
        else {}
    )
    for ns, adapter in (("llm", "evaluation_llm"), ("embedder", "evaluation_embedding")):
        instances = memory.setdefault(ns, {})
        for name, spec in prepared.get(ns, {}).items():
            instances.setdefault(name, deepcopy(spec))
        for name, spec in list(instances.items()):
            if isinstance(spec, str):
                spec = instances[name] = {"target": spec}
            if spec.get("target") in ("openai", "${AML_LLM_PROVIDER:-openai}", adapter):
                bound = prepared.get(ns, {}).get(name) or prepared[ns]["default"]
                spec["target"] = adapter
                inherited = default_doc_llm_params if (ns == "llm" and name not in orig_llm_names) else {}
                spec["params"] = {**inherited, **spec.get("params", {}), **bound.get("params", {})}
    # Every worker has its own physical index/collection names. Never use a
    # literal production index or collection from an imported file during an evaluation.
    for ns, (provider, address_key, address_env, name_key, name_env) in {
        "kv_store": ("redis", "url", "REDIS_URL", "", ""),
        "fulltext_store": ("elasticsearch", "hosts", "ES_HOSTS", "index", "ES_FULLTEXT_INDEX"),
        "entity_store": ("elasticsearch", "hosts", "ES_HOSTS", "index", "ES_FULLTEXT_INDEX_L1"),
        "vector_store": ("milvus", "uri", "MEM2_MILVUS_URI", "collection", "MEM2_MILVUS_COLLECTION"),
    }.items():
        for name, spec in list(memory.get(ns, {}).items()):
            if isinstance(spec, str):
                spec = memory[ns][name] = {"target": spec}
            if ns == "vector_store" and spec.get("params", {}).get("dim") == "${AML_EMBED_DIM:-1024}":
                spec["params"]["dim"] = prepared["globals"]["embedder_dim"]
            if spec.get("target") != provider:
                continue
            params = spec.setdefault("params", {})
            params[address_key] = "${" + address_env + "}"
            if name_key:
                mapping = sdk.NAMES.get(f"{ns}.{name}.params.{name_key}")
                slot = {"layers_l0": "_L0", "layers_l1": "_L1"}.get(name)
                params[name_key] = ("${" + (mapping or name_env + (slot or "")) + "}"
                                    + ("" if mapping or slot else "_" + name))
    for spec in memory.get("extractor", {}).values():
        if isinstance(spec, dict) and spec.get("target") == "entity_schema":
            params = spec.get("params", {})
            if params.get("schema_path"):
                schema = Path(sut) / "examples" / Path(params["schema_path"]).name
                if not schema.is_file():
                    raise ValueError(f"实体 Schema 文件不存在：{schema.name}")
                params["schema_path"] = str(schema)
    sdk.bind_evaluation_stage_llms(memory)
    rank = prepared.get("reranker", {}).get("default", {}).get("params", {})
    for params in [globals_, *(spec.get("params", {}) for spec in memory.get("reranker", {}).values()
                              if isinstance(spec, dict) and spec.get("target") == "api")]:
        for key in ("reranker_base_url", "reranker_api_key", "reranker_model"):
            if key in rank and key in params and "${" in str(params[key]):
                params[key] = rank[key]
    sdk.validate_evaluation_memory_bindings(memory)
    return memory


bind_evaluation_stage_llms = sdk.bind_evaluation_stage_llms
validate_evaluation_memory_bindings = sdk.validate_evaluation_memory_bindings
