"""Canonical-to-native compiler, console projection, canvas checks, and legacy migration."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from . import binding as _b
from . import catalog as _c
from . import profile as _p

to_sdk_canvas_projection = _p.to_sdk_canvas_projection
migrate_legacy_method_to_canonical = _p.migrate_legacy_method_to_canonical

_META: dict[str, Any] = yaml.safe_load(
    """
policies: {hierarchy_enabled: hierarchy.enabled, hierarchy_auto_derive: hierarchy.auto_derive,
  scope_require_space: scope.require_space, space_auto_create_fallback: space.auto_create_fallback,
  expired_active_target: lifecycle.expired_active.target,
  superseded_target: lifecycle.superseded.target}
stages: {time_span_merger: TimeSpanMerger, scene_segmenter: SceneSegmenter,
  event_builder: EventBuilder}
instances:
  privacy.default: {target: regex}
  router.default: {target: llm, params: {llm: default}}
  continuity.default: {target: local, params: {mode: continuity}}
  hierarchy_composer.default: {target: default, params: {llm: default}}
  abstractor.skill: {target: skill, params: {llm: default, embedder: default}}
  pipeline.default: {target: metadata}
  fs_store.default: {target: local, params: {root: "${MINI8_COMPONENT_STORE_ROOT}/files"}}
  associator.default: {target: llm, params: {llm: default}}
  feature_extractor.default: {target: keyword, params: {tokenizer: default}}
"""
)
POLICIES: dict[str, str] = _META["policies"]
_STAGES: dict[str, str] = _META["stages"]
_INSTANCES: dict[str, dict[str, Any]] = _META["instances"]


def _spec(target: str, **params: Any) -> dict[str, Any]:
    return {"target": target, "params": params} if params else {"target": target}


def _merge(original: Any, patch: Any) -> Any:
    if not isinstance(original, dict) or not isinstance(patch, dict):
        return deepcopy(patch)
    merged = deepcopy(original)
    for key, value in patch.items():
        merged[key] = _merge(original.get(key), value)
    return merged


def _sqlite(root: str, name: str) -> dict[str, Any]:
    return _spec("sqlite", db_path=f"{root}/{name}.sqlite", fixed_path=True)


def _bind_shards(memory: dict[str, Any], root: str) -> None:
    glob = memory["globals"]
    names = _b.shard_names(glob.get("evaluation_shards", "main,history"))
    res = memory.setdefault("shard_resolver", {}).setdefault("default", {})
    res["target"] = "rule_based"
    res.setdefault("params", {}).update(
        shards=names, default_shard=names[0], rules=[{"shard_from": "system_metadata.shard"}]
    )
    memory["kv_store"]["default"].setdefault("params", {}).update(
        resolver="default",
        passthrough=_sqlite(root, "passthrough"),
        placement_store=_sqlite(root, "placement"),
        table_template=_sqlite(root, "kv_{shard}"),
    )
    for ns in ("vector_store", "fulltext_store", "entity_store", "graph_store"):
        mode = glob.get(f"evaluation_{ns}_shard_mode")
        if not mode:
            continue
        stores = memory.setdefault(ns, {})
        inst = deepcopy(stores.get("default") or {"target": "memory"})
        params: dict[str, Any] = {"mode": mode, "resolver": "default", "locator": "default"}
        if mode == "shared":
            params["inner"] = inst
        elif ns == "graph_store":
            for name in names:
                memory["kv_store"]["graph_" + name] = _sqlite(root, "graph_" + name)
            params["stores"] = {s: _spec("kv", kv_store="graph_" + s) for s in names}
        else:
            st = inst.setdefault("params", {})
            sql_vec = inst["target"] in ("pgvector", "opengauss")
            id_key = next(
                (
                    k
                    for k in ("table", "index", "collection")
                    if k in st and (k != "table" or sql_vec)
                ),
                None,
            )
            if not id_key:
                raise ValueError(f"{ns} 缺少物理索引或集合名称")
            st[id_key] += "_{shard}"
            params["table_template"] = inst
        stores["default"] = {"target": "shard_routed", "params": params}


def _bind_workflows(memory: dict[str, Any], sut: Path | None, root: str) -> None:
    glob = memory["globals"]
    if not (glob.get("evaluation_video_workflow") or glob.get("evaluation_experience_workflow")):
        return
    if sut is None:
        raise ValueError("经验和视频流程需要指定被测代码目录")
    examples = Path(sut) / "examples"
    if glob.get("evaluation_experience_workflow"):
        nat = yaml.safe_load((examples / "config_experience.yml").read_text(encoding="utf-8"))
        for n in (
            "evolver",
            "extractor",
            "abstractor",
            "dedup",
            "appraiser",
            "curator",
            "retriever",
        ):
            memory[n] = _merge(nat[n], memory.get(n, {}))
        app = memory["appraiser"]["experience"]["params"]
        app["author_key"] = "${MINI8_EXPERIENCE_AUTHOR_KEY}"
        app.pop("external_thresholds", None)
        memory["scheduler"] = {"default": _spec("async_timer")}
        memory["pipeline"] = _merge(nat["pipeline"], memory.get("pipeline", {}))
        eng = memory["engine"]["default"]
        eng["params"] = _merge(nat["engine"]["default"]["params"], eng["params"])
        glob["experience"] = _merge(
            {"default_space": "own", "skill": False}, glob.get("experience", {})
        )
    if glob.get("evaluation_video_workflow"):
        nat = yaml.safe_load((examples / "config_multimodal.yml").read_text(encoding="utf-8"))[
            "memory_api"
        ]
        for n in ("asr", "normalizer", "evolver", "retriever", "extractor", "llm"):
            memory[n] = _merge(nat[n], memory.get(n, {}))
        memory["asr"]["video"]["params"]["asr_api_key"] = "${DASHSCOPE_ASR_API_KEY}"
        for n, pref in (("video_text", "TEXT"), ("video_vision", "VISION")):
            for field in ("model", "base_url", "api_key"):
                memory["llm"][n]["params"]["llm_" + field] = (
                    f"${{MINI8_VIDEO_{pref}_{field.upper()}}}"
                )
        media = {
            "scope": {"org": "${MINI8_MEDIA_ORG}", "user": "${MINI8_MEDIA_USER}"},
            "root": root + "/media",
        }
        memory["normalizer"]["default"]["params"]["routes"]["video"]["params"].update(
            asr_chunk_seconds=glob.get("evaluation_video_chunk_seconds", 600),
            temp_root=root + "/video-work",
            local_media_roots=[media],
        )
        memory["retriever"]["multimodal"]["params"].update(
            clip_top_k=glob.get("evaluation_video_clip_top_k", 10),
            event_top_k=glob.get("evaluation_video_event_top_k", 10),
        )
        memory["pipeline"] = _merge(nat["pipeline"], memory.get("pipeline", {}))
        memory["engine"]["default"]["params"]["pipeline"] = "default"


def _bind_storage_and_features(
    memory: dict[str, Any], sql_vectors: dict[str, dict[str, Any]], root: str
) -> None:
    glob = memory["globals"]
    kv = memory.get("kv_store", {}).get("default", {})
    if kv.get("target") == "sqlite":
        kv.setdefault("params", {})["db_path"] = root + "/memory.sqlite"
    elif kv.get("target") == "postgres":
        kv.setdefault("params", {}).update(
            dsn="${MINI8_POSTGRES_DSN}",
            table="${ES_FULLTEXT_INDEX}_kv",
            ssl_verify=glob.get("evaluation_kv_verify_tls", True),
            ssl_ca_cert="${MINI8_POSTGRES_CA:-}",
        )
    for name, inst in sql_vectors.items():
        gauss = inst["target"] == "opengauss"
        inst.setdefault("params", {}).update(
            dsn="${MINI8_OPENGAUSS_DSN}" if gauss else "${MINI8_POSTGRES_DSN}",
            table="${ES_FULLTEXT_INDEX}_" + name,
            ssl_verify=glob.get("evaluation_vector_verify_tls", True),
            ssl_ca_cert="${MINI8_OPENGAUSS_CA:-}" if gauss else "${MINI8_POSTGRES_CA:-}",
        )
    graph = memory.get("graph_store", {}).get("default", {})
    if graph.get("target") == "nano_graphrag":
        graph.setdefault("params", {})["working_dir"] = root + "/graph"
    elif graph.get("target") == "kv":
        graph.setdefault("params", {})["kv_store"] = "default"
    if memory.get("reranker", {}).get("default", {}).get("target") == "llm":
        memory["reranker"]["default"].setdefault("params", {})["llm"] = "default"
    if glob.get("write_document"):
        memory["markdown_store"] = {"default": _spec("local", root=root + "/markdown")}
        shadow: dict[str, Any] = {"db_path": root + "/shadow.sqlite", "tokenizer": "default"}
        if glob.get("vector_enabled"):
            shadow["embedder"] = "default"
        memory["shadow_index"] = {"default": {"target": "sqlite", "params": shadow}}
        memory["constructor"]["default"] = _spec("document")


def _bind_privacy_and_policies(
    memory: dict[str, Any], defaults: Mapping[str, Any], root: str
) -> None:
    glob = memory["globals"]
    if glob.get("privacy_enabled"):
        memory.setdefault("privacy", {}).setdefault("default", {}).setdefault("target", "regex")
        memory["privacy"]["default"].setdefault("params", {})["privacy_store"] = "private"
        raw = _spec("kv", kv_store=_sqlite(root, "private"))
        memory["privacy_store"] = {
            "private": _spec("encrypted", cryptography="privacy", raw_privacy_store=raw)
        }
        memory["cryptography"] = {"privacy": _spec("local", key_provider="privacy")}
        memory["key_provider"] = {"privacy": _spec("local", key_env="JIUWEN_PRIVACY_MASTER_KEY")}
    elif "privacy" in memory:
        glob["privacy_enabled"] = False
    if glob.get("evaluation_human_authenticator") == "passkey":
        memory["human_authenticator"] = {
            "default": _spec(
                "passkey",
                rp_id="${MINI8_PASSKEY_RP_ID}",
                origin="${MINI8_PASSKEY_ORIGIN}",
                credential_path=root + "/passkeys.sqlite",
            )
        }
    ann = memory.get("evolver", {}).get("default", {}).get("params", {}).get("layer_annotator")
    if ann:
        memory["layer_annotator"] = {ann: _spec(ann, llm="default")}
        if "evaluation_layer_annotator_threshold" in glob:
            memory["layer_annotator"][ann]["params"]["layer_annotator_threshold"] = glob[
                "evaluation_layer_annotator_threshold"
            ]
    if "policies" in glob:
        from jiuwen_memory.control.policy_impl.dict_policy_manager import _DEFAULT_POLICIES

        pols = dict(_DEFAULT_POLICIES)
        for k, v in glob["policies"].items():
            pols[POLICIES.get(k, k)] = str(v).lower() if isinstance(v, bool) else v
        glob["policies"] = pols
    if "hierarchy_profiles" in glob:
        opts = glob["hierarchy_profiles"]["time"]["stage_options"]
        glob["hierarchy_profiles"]["time"]["stage_options"] = {
            _STAGES.get(k, k): v for k, v in opts.items()
        }
        glob["hierarchy_profiles"] = _merge(
            defaults["globals"]["hierarchy_profiles"], glob["hierarchy_profiles"]
        )


def _bind_continuity(
    memory: dict[str, Any], configured: Mapping[str, Any], native_err: type[Exception]
) -> None:
    params = memory.get("continuity", {}).get("default", {}).get("params", {})
    if any(params.get(k) for k in ("relation_types", "relation_associator", "conflict_resolver")):
        if configured.get("continuity.default.params.mode") == "continuity":
            raise ValueError("任务接续 · 证据关系和冲突处理需要角色模式")
        params["mode"] = "role"
        relations = params.get("relation_types")
        if relations:
            from jiuwen_memory.common.relations.catalog import RelationCatalog

            builtins = RelationCatalog().types
            for name, row in relations.items():
                if name not in builtins:
                    row.setdefault("display_name", name)
                    row.setdefault("description", "")
            try:
                RelationCatalog(relations)
            except native_err as error:
                raise ValueError(f"continuity.default.params.relation_types · {error}") from error
    if params.get("relation_associator") == "evidence":
        memory.setdefault("associator", {})["evidence"] = _spec("evidence_llm", llm="default")
    resolver = params.get("conflict_resolver")
    if resolver:
        memory.setdefault("conflict_resolver", {})[resolver] = _spec(resolver, llm="default")
    if params.get("mode") == "role":
        memory.setdefault("graph_store", {})["evidence"] = _spec("kv", kv_store="default")
        memory.setdefault("constructor", {})["evidence"] = _spec(
            "evidence_graph", graph_store="evidence"
        )
        memory["role_view"] = {"default": _spec("bounded")}
        params.update(
            graph_store="evidence", relation_index_builder="evidence", role_view="default"
        )


def _bind_router_and_aliases(
    memory: dict[str, Any], defaults: Mapping[str, Any], native_err: type[Exception]
) -> None:
    glob = memory["globals"]
    if "router" in memory or glob.get("evaluation_route_coordinates"):
        from jiuwen_memory.construction.router import parse_route_table

        route = memory.setdefault("router", {}).setdefault("default", _spec("llm", llm="default"))
        rparams = route.setdefault("params", {})
        if "evaluation_route_coordinates" in glob:
            raw_coords = glob["evaluation_route_coordinates"].split(",")
            rparams["coord_entities"] = [s.strip() for s in raw_coords if s.strip()]
        try:
            parse_route_table(rparams)
        except native_err as error:
            raise ValueError(f"router.default.params.memory_classes · {error}") from error
    for ns in _c.NAMED_INSTANCES:
        aliases = glob.get(f"evaluation_{ns}_instances", {})
        if not aliases:
            continue
        instances = memory.setdefault(ns, {})
        originals = {**defaults.get(ns, {}), **instances}
        for alias, row in aliases.items():
            src = row["source"]
            if alias in originals or src not in originals:
                raise ValueError(
                    f"globals.evaluation_{ns}_instances · "
                    f"{alias} 的名称已存在或来源实例 {src} 未装配"
                )
            inst = deepcopy(originals[src])
            if isinstance(inst, str):
                inst = {"target": inst}
            if "new_instance" in row:
                inst["new_instance"] = row["new_instance"]
            if "llm_max_tokens" in row:
                inst.setdefault("params", {})["llm_max_tokens"] = row["llm_max_tokens"]
            instances[alias] = inst


def _bind_role_settings_and_active(memory: dict[str, Any], defaults: Mapping[str, Any]) -> None:
    for name, settings in memory["globals"].get("evaluation_llm_role_settings", {}).items():
        inst = memory.get("llm", {}).get(name)
        if not isinstance(inst, dict) or inst.get("target") != "evaluation_llm":
            raise ValueError(f"LLM · {name} 需要是已装配的评测模型实例")
        params = inst.setdefault("params", {})
        params.update(settings)
        if "llm_max_tokens" in settings:
            params["llm_token_limit_enabled"] = True
    if "config_source" not in memory:
        return
    source = memory["config_source"]["default"]
    source.setdefault("target", "dict")
    values = source.setdefault("params", {}).setdefault("values", {})
    for ns in _c.NAMED_INSTANCES:
        key = ns + "_active"
        if key not in values:
            continue
        name = values.pop(key)
        instances = memory.setdefault(ns, {})
        active = instances.get(name) or defaults.get(ns, {}).get(name)
        if not active:
            raise ValueError(
                f"config_source.default.params.values.{key} · 启动实例 {name} 尚未装配"
            )
        instances["default"] = deepcopy(active)
        values[ns + ".active"] = name


def bind_native(
    memory: dict[str, Any],
    base: Mapping[str, Any],
    configured: Mapping[str, Any],
    sut: Path | None = None,
) -> None:
    """Overlay canvas-feature options and native component bindings onto ``memory``."""
    paths = set(configured) & _c.CANVAS_PARAMETERS.keys()
    kv = memory.get("kv_store", {}).get("default", {})
    for ns in _c.STORE_PARAM_TARGETS:
        for inst in memory.get(ns, {}).values():
            if isinstance(inst, dict):
                _b.prune_storage_params(ns, inst)
    sql_vectors = {
        n: obj
        for n, obj in memory.get("vector_store", {}).items()
        if isinstance(obj, dict) and obj.get("target") in ("pgvector", "opengauss")
    }
    kv_special = kv.get("target") in ("sqlite", "postgres", "shard_routed")
    llm_rerank = memory.get("reranker", {}).get("default", {}).get("target") == "llm"
    has_native_work = bool(paths or sql_vectors or kv_special or llm_rerank)
    if not has_native_work:
        return
    from jiuwen_memory.common.errors import ValidationError as NativeValidationError
    from jiuwen_memory.config.defaults import default_config_dict

    defaults = default_config_dict()
    if "hierarchy_composer" in memory:
        memory["evolver"]["default"]["params"]["hierarchy_composer"] = "default"
    if any(p.startswith("associator.default.") for p in paths):
        memory["evolver"]["default"].setdefault("params", {}).setdefault("associator", "default")
    root = "${MINI8_COMPONENT_STORE_ROOT}"
    _bind_storage_and_features(memory, sql_vectors, root)
    _bind_privacy_and_policies(memory, defaults, root)
    for ns, name in {tuple(k.split(".")[:2]) for k in paths if not k.startswith("globals.")}:
        native = defaults.get(ns, {}).get(name) or _INSTANCES.get(f"{ns}.{name}", {})
        ref = base.get(ns, {}).get(name) or native
        if isinstance(ref, str):
            ref = {"target": ref}
        inst = memory[ns][name]
        if inst.get("target", ref.get("target")) == ref.get("target"):
            memory[ns][name] = _merge(ref, inst)
    _bind_continuity(memory, configured, NativeValidationError)
    if kv.get("target") == "shard_routed":
        _bind_shards(memory, root)
    _bind_workflows(memory, sut, root)
    _bind_router_and_aliases(memory, defaults, NativeValidationError)
    _bind_role_settings_and_active(memory, defaults)


def to_console_fields(canonical_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Translate canonical method doc into fields consumed by console/target builders."""
    canon = _p.validate_canonical_method(canonical_doc)
    resolved_tree = _p.apply_layers(canon["feature_packs"], canon["overrides"])
    flat = _p.flatten_leaf_map(resolved_tree)
    api_rerank = bool(
        flat.get("globals.rerank_enabled") and flat.get("reranker.default.target") == "api"
    )
    needs_sdk = (
        canon["access_mode"] == "mcp"
        or bool(flat.get("globals.schema_enabled"))
        or bool(flat.get("globals.entity_enabled"))
        or api_rerank
    )
    fields: dict[str, Any] = {
        "engine": canon["engine"],
        "access_mode": canon["access_mode"],
        "infer": bool(flat.get("globals.add_infer", False)),
        "classifier": str(flat.get("classifier.default.target") or "keyword"),
        "rewrite": bool(flat.get("query_parser.default.params.rewrite_enabled", False)),
        "overrides": {
            k: v for k, v in flat.items() if k in _c.PARAMETERS and _c.PARAMETERS[k]["default"] != v
        },
        "canonical_profile": canon,
    }
    if needs_sdk:
        fields["sdk_profile"] = _p.to_sdk_canvas_projection(resolved_tree)
    return fields


_STORE_TARGET_BY_NS: dict[str, str] = {
    "kv_store": "redis",
    "fulltext_store": "elasticsearch",
    "entity_store": "elasticsearch",
    "vector_store": "milvus",
}


def _ensure_store_bindings(memory: dict[str, Any]) -> None:
    """Backfill required port/index/collection env bindings on standard store instances."""
    for mapping in (_c.PORTS, _c.NAMES):
        for path, env_var in mapping.items():
            parts = path.split(".")
            if len(parts) != 4 or parts[2] != "params":
                continue
            ns, inst_name, _, param = parts
            expected_target = _STORE_TARGET_BY_NS.get(ns)
            inst = memory.get(ns, {}).get(inst_name)
            if not isinstance(inst, dict) or inst.get("target") != expected_target:
                continue
            params = inst.setdefault("params", {})
            if isinstance(params, dict) and not params.get(param):
                params[param] = f"${{{env_var}}}"
    vec_default = (memory.get("vector_store", {}).get("default") or {}).get("params") or {}
    for inst in (memory.get("vector_store") or {}).values():
        if not isinstance(inst, dict) or inst.get("target") != "milvus":
            continue
        params = inst.setdefault("params", {})
        if isinstance(params, dict):
            params.setdefault("metric_type", vec_default.get("metric_type", "IP"))
            params.setdefault("consistency_level", vec_default.get("consistency_level", "Session"))


def compile_canonical_to_memory_api(
    base_memory_api: Mapping[str, Any],
    canonical_doc: Mapping[str, Any],
    *,
    sut: Path | None = None,
    embedding_dimensions: int | None = None,
) -> dict[str, Any]:
    """Compile a canonical pure-method document onto an evaluation ``memory_api`` template."""
    res = _p.resolve_canonical_method(canonical_doc)
    canon, resolved = res["canonical"], res["resolved"]
    memory = deepcopy(dict(base_memory_api))
    _c.ensure_secondary_scorer_instance(memory)
    for path, val in _p.flatten_leaf_map(resolved).items():
        if not _c.is_forbidden_override_key(path):
            _p.set_dotted(memory, path, val)
    _ensure_store_bindings(memory)
    base_embed = base_memory_api.get("embedder", {}).get("default", {}).get("target")
    if (
        memory.get("embedder", {}).get("default", {}).get("target") == "openai"
        and base_embed == "evaluation_embedding"
    ):
        memory["embedder"]["default"]["target"] = "evaluation_embedding"
    if embedding_dimensions is not None:
        memory["globals"]["embedder_dim"] = embedding_dimensions
        for name in ("default", "schema_entities", "layers_l0", "layers_l1"):
            inst = memory.get("vector_store", {}).get(name)
            if inst is not None:
                inst.setdefault("params", {})["dim"] = embedding_dimensions
    memory["retriever"]["default"]["params"].setdefault("secondary_scorer", "default")
    cparams = memory["constructor"]["default"].setdefault("params", {})
    for dep, inst in _c.EXAMPLE["constructor"]["default"]["params"].items():
        cparams.setdefault(dep, inst)
    ext_params = memory.get("extractor", {}).get("default", {}).get("params", {})
    schema_sha256 = ""
    if (
        memory.get("globals", {}).get("schema_enabled")
        and sut is not None
        and isinstance(ext_params, dict)
    ):
        raw_schema = str(ext_params.get("schema_path") or "")
        sfile = Path(sut) / "examples" / Path(raw_schema).name if raw_schema else None
        if sfile is not None and sfile.is_file():
            ext_params["schema_path"] = str(sfile)
            schema_sha256 = hashlib.sha256(sfile.read_bytes()).hexdigest()
    _c.apply_engine(memory, canon["engine"])
    memory["engine"]["default"]["params"].update(
        resolved.get("engine", {}).get("default", {}).get("params", {})
    )
    bind_native(memory, base_memory_api, canon["overrides"], sut)
    out: dict[str, Any] = {"memory_api": memory, "config_fingerprint": res["config_fingerprint"]}
    if schema_sha256:
        out["entity_schema_sha256"] = schema_sha256
    return out


def canonical_catalog(*, extra_schema: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return UI metadata for progressive Level 1/2/3 canonical profile editors."""
    out: dict[str, Any] = {
        "schema_version": _c.CANONICAL_SCHEMA_VERSION,
        "engines": _c.ENGINES,
        "default_engine": _c.DEFAULT_ENGINE,
        "base_presets": list(_c.BASE_PRESETS.values()),
        "feature_packs": list(_c.FEATURE_PACKS.values()),
        "high_freq_params": list(_c.HIGH_FREQ_PARAMS),
        "sdk_canvas": _b.sdk_catalog(method=True),
        "feature_inventory": _c.load_feature_inventory(),
    }
    if isinstance(extra_schema, Mapping) and extra_schema:
        out["sut_schema"] = dict(extra_schema)
    return out


catalog = canonical_catalog
