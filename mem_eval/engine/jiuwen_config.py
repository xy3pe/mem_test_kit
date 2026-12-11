"""Prepare and validate the canonical Jiuwen feature arms."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from mem_eval.common.hashing import sha256_bytes

if TYPE_CHECKING:
    from jiuwen_memory.config.config import Config

ARMS: dict[str, tuple[bool, bool]] = {
    "jiuwen-st": (True, False),
    "jiuwen-st-rewrite": (True, True),
    "jiuwen-raw": (False, False),
}

_OFF: tuple[str, ...] = (
    "graph_enabled",
    "rerank_enabled",
    "layers_index_enabled",
    "secondary_rank_enabled",
    "entity_enabled",
    "use_property_merge",
    "schema_temporal_auto_enabled",
    "importance_category_prompt_enabled",
)

_RAW_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("classifier", "keyword"),
    ("abstractor", "concat"),
    ("associator", "keyword"),
)

_REWRITE_LLM_SPEC: dict[str, Any] = {
    "target": "evaluation_llm",
    "params": {"stage": "query_rewrite"},
}


def _load_schema_types(schema_path: Path) -> list[Any]:
    from jiuwen_memory.construction.entity_schema import EntitySchemaCatalog

    return list(EntitySchemaCatalog.from_file(schema_path.resolve()).list_types())


def _load_yaml_layer(path: str | Path) -> dict[str, Any]:
    from jiuwen_memory_entry.core.config_loader import load_layer

    loaded = load_layer(str(path))
    if not isinstance(loaded, dict):
        raise ValueError("memory config layer must be a mapping")
    return loaded


def _build_jiuwen_config(config_payload: dict[str, Any]) -> Config:
    from jiuwen_memory.config.config import Config as JiuwenConfig

    return JiuwenConfig.from_dict(config_payload)


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value in ("true", "false"):
        return value == "true"
    raise ValueError(f"{name} must be true or false")


def _arm_config(
    base: dict[str, Any],
    arm: str,
    schema_path: str,
    schema_digest: str,
) -> dict[str, Any]:
    payload = deepcopy(base)
    payload["jiuwen_arm"] = arm
    memory = payload["memory_api"]
    st, rewrite = ARMS[arm]
    memory["globals"].update(
        {
            **dict.fromkeys(_OFF, False),
            "add_infer": st,
            "vector_enabled": True,
            "schema_enabled": st,
            "schema_temporal_enabled": st,
            "hierarchy_profiles": None,
        }
    )
    memory["query_parser"]["default"]["params"].update(
        rewrite_enabled=rewrite,
        llm="rewrite",
    )
    memory["retriever"]["default"]["params"]["schema_temporal_auto_enabled"] = False
    if st:
        payload["entity_schema_sha256"] = schema_digest
        memory["extractor"]["default"] = {
            "target": "entity_schema",
            "params": {
                "llm": "extract",
                "schema_path": schema_path,
                "extractor_max_attempts": 1,
            },
        }
        memory["evolver"]["default"] = {
            "target": "schema_orchestrating",
            "params": {
                "extractor": "default",
                "index_builder": "default",
                "kv_store": "default",
                "llm": "extract",
                "hierarchy_composer": None,
            },
        }
        # L0 is inactive for layered memory in all three arms. Use the same
        # allocated physical slot for the native schema entity index.
        for port in ("fulltext_store", "vector_store"):
            memory[port]["schema_entities"] = memory[port].pop("layers_l0")
    else:
        for component, target in (
            ("classifier", "keyword"),
            ("extractor", "keyword"),
            ("abstractor", "concat"),
            ("associator", "keyword"),
        ):
            memory[component]["default"] = {"target": target}
    return payload


def prepare_jiuwen_arms(base_path: Path, schema_path: Path, output: Path) -> None:
    """Materialize and validate all canonical Jiuwen arm configs into ``output``."""
    base = yaml.safe_load(base_path.read_text(encoding="utf-8"))
    schema = schema_path.read_bytes()
    if not _load_schema_types(schema_path):
        raise ValueError("entity schema must define at least one entity type")
    output.mkdir(parents=True, exist_ok=True)
    (output / "entity_schema.json").write_bytes(schema)
    schema_digest = sha256_bytes(schema)
    for arm in ARMS:
        path = output / f"{arm}.yml"
        rendered = yaml.safe_dump(
            _arm_config(base, arm, "entity_schema.json", schema_digest),
            sort_keys=False,
        )
        path.write_text(rendered, encoding="utf-8")
        load_jiuwen_config(path)


def _validate_arm_globals(arm: str, memory: dict[str, Any], st: bool) -> None:
    flags = memory["globals"]
    expected_flags = {
        **dict.fromkeys(_OFF, False),
        "add_infer": st,
        "vector_enabled": True,
        "schema_enabled": st,
        "schema_temporal_enabled": st,
    }
    for name, expected in expected_flags.items():
        if flags.get(name) is not expected:
            raise ValueError(f"{arm} requires {name}={str(expected).lower()}")
    checked_keys = (*_OFF, "schema_enabled", "schema_temporal_enabled", "vector_enabled")
    for namespace, instances in memory.items():
        if namespace in {"globals", "prompts"}:
            continue
        for instance in instances.values():
            if not isinstance(instance, dict):
                continue
            for name, value in instance.get("params", {}).items():
                if name in checked_keys and value is not flags[name]:
                    raise ValueError(f"{arm} has conflicting component override: {name}")


def _validate_arm_retrieval(arm: str, memory: dict[str, Any], rewrite: bool) -> None:
    parser = memory["query_parser"]["default"]
    parser_params = parser["params"]
    rewrite_ok = (
        parser["target"] == "simple"
        and parser_params.get("rewrite_enabled") is rewrite
        and parser_params.get("llm") == "rewrite"
    )
    if not rewrite_ok or memory["llm"]["rewrite"] != _REWRITE_LLM_SPEC:
        raise ValueError(f"{arm} has incorrect query rewrite wiring")

    retriever = memory["retriever"]["default"]
    retriever_params = retriever["params"]
    retriever_ok = (
        retriever["target"] == "pipeline"
        and retriever_params.get("query_parser") == "default"
        and retriever_params.get("schema_temporal_auto_enabled") is False
    )
    if not retriever_ok or memory["globals"]["hierarchy_profiles"] is not None:
        raise ValueError(f"{arm} has incorrect retrieval or hierarchy wiring")


def _validate_st_construction(
    arm: str,
    raw: dict[str, Any],
    memory: dict[str, Any],
    path: Path,
) -> None:
    extractor = memory["extractor"]["default"]
    evolver = memory["evolver"]["default"]
    extractor_ok = (
        extractor["target"] == "entity_schema" and extractor["params"].get("llm") == "extract"
    )
    evolver_params = evolver["params"]
    evolver_ok = (
        evolver["target"] == "schema_orchestrating"
        and evolver_params.get("extractor") == "default"
        and evolver_params.get("llm") == "extract"
    )
    composer_off = evolver_params.get("hierarchy_composer", "default") is None
    if not extractor_ok or not evolver_ok or not composer_off:
        raise ValueError(f"{arm} has incorrect schema construction wiring")

    for port, target, locator in (
        ("fulltext_store", "elasticsearch", "index"),
        ("vector_store", "milvus", "collection"),
    ):
        entity_store = memory[port].get("schema_entities", {})
        if entity_store.get("target") != target or not entity_store.get("params", {}).get(locator):
            raise ValueError(f"{arm} requires persistent schema_entities {port}")

    catalog = (path.parent / extractor["params"]["schema_path"]).resolve()
    if sha256_bytes(catalog.read_bytes()) != raw.get("entity_schema_sha256"):
        raise ValueError(f"{arm} entity schema digest mismatch")
    if not _load_schema_types(catalog):
        raise ValueError(f"{arm} entity schema is empty")
    extractor["params"]["schema_path"] = str(catalog)


def _validate_raw_construction(arm: str, memory: dict[str, Any]) -> None:
    extractor = memory["extractor"]["default"]
    evolver = memory["evolver"]["default"]
    core_ok = extractor["target"] == "keyword" and evolver["target"] == "orchestrating_evaluation"
    components_ok = all(
        memory[component]["default"]["target"] == target for component, target in _RAW_COMPONENTS
    )
    if not core_ok or not components_ok:
        raise ValueError(f"{arm} requires the no-LLM raw construction components")


def _validate_arm(raw: dict[str, Any], memory: dict[str, Any], path: Path) -> None:
    arm = raw["jiuwen_arm"]
    if not isinstance(arm, str) or arm not in ARMS:
        raise ValueError("unknown jiuwen_arm")
    st, rewrite = ARMS[arm]
    _validate_arm_globals(arm, memory, st)
    _validate_arm_retrieval(arm, memory, rewrite)
    if st:
        _validate_st_construction(arm, raw, memory, path)
    else:
        _validate_raw_construction(arm, memory)


def load_jiuwen_config(path: str | Path) -> tuple[Config, dict[str, Any], str | None]:
    """Load, validate, and build a Jiuwen ``Config`` along with its normalized mapping and arm."""
    raw = _load_yaml_layer(path)
    payload = raw.get("memory_api", raw)
    if not isinstance(payload, dict):
        raise ValueError("memory config root must be a mapping")
    flags = payload.setdefault("globals", {})
    for name in ("add_infer", "schema_enabled", "schema_temporal_enabled"):
        if name in flags:
            flags[name] = _parse_bool(flags[name], name)
    if "add_infer" not in flags:
        raise ValueError("canonical memory config requires globals.add_infer")
    if flags.get("schema_temporal_enabled") and not flags.get("schema_enabled"):
        raise ValueError("schema_temporal_enabled requires schema_enabled")
    for parser in payload.get("query_parser", {}).values():
        if isinstance(parser, dict) and "rewrite_enabled" in parser.get("params", {}):
            params = parser["params"]
            params["rewrite_enabled"] = _parse_bool(params["rewrite_enabled"], "rewrite_enabled")
    arm = raw.get("jiuwen_arm")
    if "jiuwen_arm" in raw:
        _validate_arm(raw, payload, Path(path).resolve())
    # add_infer is an evaluator request policy; the SUT reads it from each Add.
    filtered_globals = {k: v for k, v in flags.items() if k != "add_infer"}
    config_payload = {**payload, "globals": filtered_globals}
    return _build_jiuwen_config(config_payload), payload, arm


__all__ = [
    "ARMS",
    "load_jiuwen_config",
    "prepare_jiuwen_arms",
]
