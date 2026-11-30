"""Prepare and validate the canonical Jiuwen feature arms."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml
from jiuwen_memory.config.config import Config
from jiuwen_memory.construction.entity_schema import EntitySchemaCatalog
from jiuwen_memory_entry.core.config_loader import load_layer


ARMS = {
    "jiuwen-st": (True, False),
    "jiuwen-st-rewrite": (True, True),
    "jiuwen-raw": (False, False),
}

_OFF = (
    "graph_enabled", "rerank_enabled", "layers_index_enabled",
    "secondary_rank_enabled", "entity_enabled", "use_property_merge",
    "schema_temporal_auto_enabled", "importance_category_prompt_enabled",
)


def _bool(value: Any, name: str) -> bool:
    if type(value) is bool:
        return value
    if isinstance(value, str) and value in ("true", "false"):
        return value == "true"
    raise ValueError(f"{name} must be true or false")


def _arm_config(base: dict, arm: str, schema_path: str, schema_digest: str) -> dict:
    payload = deepcopy(base)
    payload["jiuwen_arm"] = arm
    memory = payload["memory_api"]
    st, rewrite = ARMS[arm]
    memory["globals"].update(
        {**dict.fromkeys(_OFF, False), "add_infer": st, "vector_enabled": True,
         "schema_enabled": st, "schema_temporal_enabled": st,
         "hierarchy_profiles": None}
    )
    memory["query_parser"]["default"]["params"].update(
        rewrite_enabled=rewrite, llm="rewrite",
    )
    memory["retriever"]["default"]["params"]["schema_temporal_auto_enabled"] = False
    if st:
        payload["entity_schema_sha256"] = schema_digest
        memory["extractor"]["default"] = {
            "target": "entity_schema",
            "params": {"llm": "extract", "schema_path": schema_path,
                       "extractor_max_attempts": 1},
        }
        memory["evolver"]["default"] = {
            "target": "schema_orchestrating",
            "params": {"extractor": "default", "index_builder": "default",
                       "kv_store": "default", "llm": "extract",
                       "hierarchy_composer": None},
        }
        # L0 is inactive for layered memory in all three arms. Use the same
        # allocated physical slot for the native schema entity index.
        for port in ("fulltext_store", "vector_store"):
            memory[port]["schema_entities"] = memory[port].pop("layers_l0")
    else:
        for component, target in (
            ("classifier", "keyword"), ("extractor", "keyword"),
            ("abstractor", "concat"), ("associator", "keyword"),
        ):
            memory[component]["default"] = {"target": target}
    return payload


def prepare_jiuwen_arms(base_path: Path, schema_path: Path, output: Path) -> None:
    base = yaml.safe_load(base_path.read_text(encoding="utf-8"))
    schema = schema_path.read_bytes()
    if not EntitySchemaCatalog.from_file(schema_path.resolve()).list_types():
        raise ValueError("entity schema must define at least one entity type")
    output.mkdir(parents=True, exist_ok=True)
    (output / "entity_schema.json").write_bytes(schema)
    for arm in ARMS:
        path = output / f"{arm}.yml"
        path.write_text(yaml.safe_dump(_arm_config(
            base, arm, "entity_schema.json", sha256(schema).hexdigest(),
        ), sort_keys=False), encoding="utf-8")
        load_jiuwen_config(path)


def _validate_arm(raw: dict, memory: dict, path: Path) -> None:
    arm = raw["jiuwen_arm"]
    if not isinstance(arm, str) or arm not in ARMS:
        raise ValueError("unknown jiuwen_arm")
    st, rewrite = ARMS[arm]
    flags = memory["globals"]
    for name, expected in {
        **dict.fromkeys(_OFF, False), "add_infer": st, "vector_enabled": True,
        "schema_enabled": st, "schema_temporal_enabled": st,
    }.items():
        if flags.get(name) is not expected:
            raise ValueError(f"{arm} requires {name}={str(expected).lower()}")
    for namespace, instances in memory.items():
        if namespace in {"globals", "prompts"}:
            continue
        for instance in instances.values():
            if not isinstance(instance, dict):
                continue
            for name, value in instance.get("params", {}).items():
                if name in (*_OFF, "schema_enabled", "schema_temporal_enabled", "vector_enabled"):
                    if value is not flags[name]:
                        raise ValueError(f"{arm} has conflicting component override: {name}")
    parser = memory["query_parser"]["default"]
    retriever = memory["retriever"]["default"]
    if (parser["target"] != "simple" or parser["params"].get("rewrite_enabled") is not rewrite
        or parser["params"].get("llm") != "rewrite"
        or memory["llm"]["rewrite"] != {"target": "evaluation_llm", "params": {"stage": "query_rewrite"}}):
        raise ValueError(f"{arm} has incorrect query rewrite wiring")
    if (retriever["target"] != "pipeline" or retriever["params"].get("query_parser") != "default"
        or retriever["params"].get("schema_temporal_auto_enabled") is not False
        or flags["hierarchy_profiles"] is not None):
        raise ValueError(f"{arm} has incorrect retrieval or hierarchy wiring")
    extractor = memory["extractor"]["default"]
    evolver = memory["evolver"]["default"]
    if st:
        if (extractor["target"] != "entity_schema" or extractor["params"].get("llm") != "extract"
            or evolver["target"] != "schema_orchestrating"
            or evolver["params"].get("extractor") != "default"
            or evolver["params"].get("llm") != "extract"
            or evolver["params"].get("hierarchy_composer", "default") is not None):
            raise ValueError(f"{arm} has incorrect schema construction wiring")
        for port, target, locator in (
            ("fulltext_store", "elasticsearch", "index"),
            ("vector_store", "milvus", "collection"),
        ):
            entity_store = memory[port].get("schema_entities", {})
            if entity_store.get("target") != target or not entity_store.get("params", {}).get(locator):
                raise ValueError(f"{arm} requires persistent schema_entities {port}")
        catalog = (path.parent / extractor["params"]["schema_path"]).resolve()
        if sha256(catalog.read_bytes()).hexdigest() != raw.get("entity_schema_sha256"):
            raise ValueError(f"{arm} entity schema digest mismatch")
        if not EntitySchemaCatalog.from_file(catalog).list_types():
            raise ValueError(f"{arm} entity schema is empty")
        extractor["params"]["schema_path"] = str(catalog)
    elif (extractor["target"] != "keyword" or evolver["target"] != "orchestrating_evaluation"
          or any(memory[component]["default"]["target"] != target for component, target in (
              ("classifier", "keyword"), ("abstractor", "concat"), ("associator", "keyword"),
          ))):
        raise ValueError(f"{arm} requires the no-LLM raw construction components")


def load_jiuwen_config(path: str | Path) -> tuple[Config, dict, str | None]:
    raw = load_layer(str(path))
    payload = raw.get("memory_api", raw)
    if not isinstance(payload, dict):
        raise ValueError("memory config root must be a mapping")
    flags = payload.setdefault("globals", {})
    for name in ("add_infer", "schema_enabled", "schema_temporal_enabled"):
        if name in flags:
            flags[name] = _bool(flags[name], name)
    if "add_infer" not in flags:
        raise ValueError("canonical memory config requires globals.add_infer")
    if flags.get("schema_temporal_enabled") and not flags.get("schema_enabled"):
        raise ValueError("schema_temporal_enabled requires schema_enabled")
    for parser in payload.get("query_parser", {}).values():
        if isinstance(parser, dict) and "rewrite_enabled" in parser.get("params", {}):
            params = parser["params"]
            params["rewrite_enabled"] = _bool(params["rewrite_enabled"], "rewrite_enabled")
    arm = raw.get("jiuwen_arm")
    if "jiuwen_arm" in raw:
        _validate_arm(raw, payload, Path(path).resolve())
    # add_infer is an evaluator request policy; the SUT reads it from each Add.
    config_payload = {**payload, "globals": {k: v for k, v in flags.items() if k != "add_infer"}}
    return Config.from_dict(config_payload), payload, arm
