"""SystemProfile diffing, 1D parameter sweep preview, and 4D launch config assembly."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from mem_eval.engine import method_profile as mp
from mem_eval_workbench.server.services import environment_service as environments
from mem_eval_workbench.server.services import memory_overrides as overrides_mod
from mem_eval_workbench.server.services import native_profiles as native
from mem_eval_workbench.server.services.profile_store import (
    FORBIDDEN_SYSTEM_METHOD_KEYS,
    normalize_slug,
)


@dataclass(frozen=True)
class TaskAssemblyOptions:
    """Optional runtime and naming inputs for ``assemble_task_config``."""

    runtime: Mapping[str, Any] | None = None
    sut_source_cfg: Mapping[str, Any] | None = None
    bench: Path | None = None
    name_override: str = ""


def diff_profiles(
    prof_a: Mapping[str, Any],
    prof_b: Mapping[str, Any],
    doc_a: Mapping[str, Any],
    doc_b: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute a line-by-line YAML diff between two SystemProfiles."""
    yaml_a = native.dump(doc_a)
    yaml_b = native.dump(doc_b)
    lines_a = yaml_a.splitlines()
    lines_b = yaml_b.splitlines()
    diff_lines: list[dict[str, str]] = []
    matcher = SequenceMatcher(None, lines_a, lines_b)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            diff_lines.extend({"kind": "same", "text": line} for line in lines_a[i1:i2])
        elif tag in ("delete", "replace"):
            diff_lines.extend({"kind": "removed", "text": line} for line in lines_a[i1:i2])
            if tag == "replace":
                diff_lines.extend({"kind": "added", "text": line} for line in lines_b[j1:j2])
        elif tag == "insert":
            diff_lines.extend({"kind": "added", "text": line} for line in lines_b[j1:j2])
    return {
        "a": {
            "id": prof_a["id"],
            "name": prof_a["name"],
            "fingerprint": prof_a["config_fingerprint"],
        },
        "b": {
            "id": prof_b["id"],
            "name": prof_b["name"],
            "fingerprint": prof_b["config_fingerprint"],
        },
        "same_fingerprint": prof_a["config_fingerprint"] == prof_b["config_fingerprint"],
        "yaml_a": yaml_a,
        "yaml_b": yaml_b,
        "lines": diff_lines,
    }


def apply_sweep_value(clone: dict[str, Any], key: str, val: Any) -> None:
    """Mutate a cloned SystemProfile dictionary for one 1D sweep candidate value."""
    subject = str(clone["subject_id"])
    if key == "cutoff":
        clone["cutoff"] = val
        clone["cutoffs"] = [val]
        return
    if subject == "agent_memory":
        method = deepcopy(dict(clone["method"]))
        if key in ("engine", "access_mode"):
            method[key] = val
        else:
            overrides = dict(method.get("overrides") or {})
            overrides[key] = val
            method["overrides"] = overrides
        clone["method"] = method
        return
    sp = dict((clone["method"] or {}).get("system_params") or {})
    if key not in sp:
        raise ValueError(f"竞品 {subject} 不支持扫描参数: {key}")
    sp[key] = val
    clone["method"] = {"system_params": sp}


def validate_sweep_request(param_key: str, values: Any, max_variants: int = 8) -> str:
    """Validate 1D sweep parameter key and candidate values list."""
    key = str(param_key or "").strip()
    if not key:
        raise ValueError("请指定要扫描的参数键名（param_key）")
    if not isinstance(values, list) or len(values) < 2:
        raise ValueError("参数扫描至少需要 2 个候选值")
    if len(values) > max_variants:
        raise ValueError(f"单次 1D 变体扫描最多支持 {max_variants} 个候选值")
    if key in FORBIDDEN_SYSTEM_METHOD_KEYS:
        raise ValueError(f"禁止扫描非方法参数: {key}")
    return key


def clone_for_sweep(
    system_profile: Mapping[str, Any], key: str, val: Any, idx: int
) -> dict[str, Any]:
    """Create one swept SystemProfile draft ready for validation."""
    clone = deepcopy(dict(system_profile))
    slug = normalize_slug(str(val), f"v{idx}")
    leaf = key.split(".")[-1]
    clone["id"] = normalize_slug(f"{system_profile['id']}__{leaf}_{slug}", f"sw_{idx}")
    clone["name"] = f"{system_profile['name']} [{leaf}={val}]"
    clone["daily_routine"] = False
    clone["routine_config_group"] = ""
    clone["routine_target_id"] = ""
    apply_sweep_value(clone, key, val)
    return clone


def build_sweep_variants(
    system_profile: Mapping[str, Any],
    param_key: str,
    values: Any,
    callbacks: tuple[Any, Any, Any],
    max_variants: int = 8,
) -> list[dict[str, Any]]:
    """Expand a 1D parameter sweep using ``(validate_fn, native_doc_fn, fp_fn)``."""
    validate_fn, native_doc_fn, fp_fn = callbacks
    key = validate_sweep_request(param_key, values, max_variants=max_variants)
    variants: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    for idx, val in enumerate(values):
        clone = clone_for_sweep(system_profile, key, val, idx)
        validated = validate_fn(clone, profile_id=clone["id"])
        validated["native_config"] = native_doc_fn(clone)
        validated["source_method"] = deepcopy(validated["method"])
        validated["config_fingerprint"] = fp_fn(validated)
        validated["revision"] = int(system_profile.get("revision") or 1)
        duplicate = validated["config_fingerprint"] in seen_fps
        seen_fps.add(validated["config_fingerprint"])
        variants.append(
            {
                "index": idx,
                "param_key": key,
                "value": val,
                "label": validated["name"],
                "config_fingerprint": validated["config_fingerprint"],
                "duplicate": duplicate,
                "profile": validated,
            }
        )
    return variants


def assemble_task_config(
    system_profile: Mapping[str, Any],
    model_profile: Mapping[str, Any],
    sample: Any,
    native_doc: Mapping[str, Any],
    options: TaskAssemblyOptions | None = None,
) -> dict[str, Any]:
    """Assemble an executable task configuration from orthogonal 4D inputs."""
    opts = options or TaskAssemblyOptions()
    rt = dict(opts.runtime or {})
    roles = model_profile["roles"]
    main_llm = roles["memory_llm"]
    subject = str(system_profile["subject_id"])
    method = system_profile["method"]
    env_cfg = rt.get("environment") or environments.default_environment(subject, opts.bench)
    cache = rt.get("cache") or {"llm": True, "embedding": True}
    base_cfg: dict[str, Any] = {
        "subject_id": subject,
        "name": opts.name_override.strip() or str(system_profile["name"]),
        "sample": sample,
        "endpoint": main_llm["base_url"],
        "model": main_llm["model"],
        "max_tokens": int(main_llm["max_tokens"]),
        "cutoff": int(system_profile["cutoff"]),
        "cache": dict(cache),
        "cache_scope": str(rt.get("cache_scope") or "shared_ro"),
        "environment": dict(env_cfg),
    }
    if subject == "agent_memory":
        fields = mp.to_console_fields(method)
        base_cfg.update(
            {
                "engine": fields.get("engine", overrides_mod.DEFAULT_ENGINE),
                "access_mode": fields.get("access_mode", "sdk"),
                "backend_mode": str(rt.get("backend_mode") or "ephemeral-docker"),
                "sut_source": dict(opts.sut_source_cfg or {}),
                "workers": int(rt.get("workers") or 16),
                "infer": bool(fields.get("infer", False)),
                "classifier": str(fields.get("classifier") or "keyword"),
                "rewrite": bool(fields.get("rewrite", False)),
                "redis_port": int(rt.get("redis_port") or 16483),
                "es_port": int(rt.get("es_port") or 19200),
                "milvus_port": int(rt.get("milvus_port") or 19539),
                "overrides": dict(fields.get("overrides") or {}),
                "native_config": deepcopy(dict(native_doc)),
            }
        )
        if fields.get("canonical_profile"):
            base_cfg["canonical_profile"] = deepcopy(fields["canonical_profile"])
        if fields.get("sdk_profile"):
            base_cfg["sdk_profile"] = deepcopy(fields["sdk_profile"])
    else:
        base_cfg["system_params"] = dict(method["system_params"])
    return base_cfg


def profile_metadata_for_target(
    system_profile: Mapping[str, Any],
    model_profile: Mapping[str, Any],
) -> dict[str, Any]:
    """Return structured provenance metadata attached to targets and reports."""
    roles = model_profile["roles"]
    reranker = roles.get("reranker") or {}
    return {
        "system_profile_id": system_profile["id"],
        "system_profile_name": system_profile["name"],
        "system_profile_revision": int(system_profile.get("revision") or 1),
        "config_fingerprint": str(system_profile["config_fingerprint"]),
        "model_profile_id": model_profile["id"],
        "model_profile_name": model_profile["name"],
        "sut_model_fingerprint": str(model_profile["sut_model_fingerprint"]),
        "judge_model_fingerprint": str(model_profile["judge_model_fingerprint"]),
        "judge_model": str(roles["judge_llm"]["model"]),
        "judge_base_url": str(roles["judge_llm"]["base_url"]),
        "qa_model": str(roles["qa_llm"]["model"]),
        "embedding_model": str(roles["embedding"]["model"]),
        "reranker_model": str(reranker["model"]) if reranker.get("enabled") else "",
    }
