"""Task default configuration, subject catalog, and JSON config validation."""

from __future__ import annotations

import os
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from mem_eval_workbench.server.config import DEFAULT_LLM_MODEL, default_llm_endpoint
from mem_eval_workbench.server.services import environment_service as environments
from mem_eval_workbench.server.services import memory_overrides as mo
from mem_eval_workbench.server.services import native_profiles as native
from mem_eval_workbench.server.services import sampling_service as sampling
from mem_eval_workbench.server.services import sdk_profile_service as sdk
from mem_eval_workbench.server.services import task_store as store
from mem_eval_workbench.server.services.profile_store import (
    COMPETITOR_FIELDS,
    locate_daily_suite_path,
)

DEFAULT_WORKERS = 32
COMMON_CONFIG_FIELDS = ("endpoint", "model", "max_tokens", "sample", "cache", "cache_scope")


def default_workers(fallback: int = DEFAULT_WORKERS) -> int:
    """Read worker concurrency from MINI8_WORKERS or return clamped fallback."""
    raw = os.getenv("MINI8_WORKERS", "").strip()
    if raw:
        try:
            return max(1, min(40, int(raw)))
        except ValueError:
            pass
    return max(1, min(40, int(fallback)))


def empty_sut_source() -> dict[str, str]:
    """Return an empty SUT source selector dict."""
    try:
        from mem_eval_workbench.daily.sut_source import EMPTY_SUT_SOURCE

        return dict(EMPTY_SUT_SOURCE)
    except ImportError:
        return {"mode": "default", "repo_url": "", "ref": "", "mr": ""}


def normalize_sut_source(raw: Any, *, allow_local: bool = False) -> dict[str, str]:
    """Normalize a SUT source payload via ``daily.sut_source`` when available."""
    try:
        from mem_eval_workbench.daily.sut_source import normalize_sut_source as _norm

        return dict(_norm(raw, allow_local=allow_local))
    except ImportError:
        if not isinstance(raw, Mapping):
            return empty_sut_source()
        return {
            "mode": str(raw.get("mode") or "default").strip(),
            "repo_url": str(raw.get("repo_url") or "").strip(),
            "ref": str(raw.get("ref") or "").strip(),
            "mr": str(raw.get("mr") or "").strip(),
        }


def default_task_config() -> dict[str, Any]:
    """Return the baseline Agent Memory task configuration with desensitized endpoint."""
    return {
        "subject_id": "agent_memory",
        "engine": mo.DEFAULT_ENGINE,
        "access_mode": "sdk",
        "environment": environments.default_environment("agent_memory"),
        "cache": dict(environments.profiles().get("cache_defaults") or store.HISTORICAL_CACHE),
        "cache_scope": "shared_ro",
        "backend_mode": "external",
        "sut_source": empty_sut_source(),
        "name": "Agent Memory 单题验证",
        "sample": "one",
        "endpoint": default_llm_endpoint(),
        "model": DEFAULT_LLM_MODEL,
        "max_tokens": 4096,
        "workers": 1,
        "cutoff": 10,
        "infer": False,
        "classifier": "keyword",
        "rewrite": False,
        "redis_port": 16483,
        "es_port": 19200,
        "milvus_port": 19539,
        "overrides": {},
    }


@lru_cache(maxsize=4)
def subject_catalog(kit: Path | None = None) -> dict[str, dict[str, Any]]:
    """Build catalog of supported subjects (Agent Memory + enabled competitors)."""
    base_default = default_task_config()
    subjects: dict[str, dict[str, Any]] = {
        "agent_memory": {"label": "Agent Memory", "config": base_default}
    }
    suite_path = locate_daily_suite_path(kit)
    if not suite_path.is_file():
        return subjects
    targets = (yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}).get("targets") or []
    for subject, fields in COMPETITOR_FIELDS.items():
        target = next(
            (t for t in targets if t.get("subject_id") == subject and t.get("enabled")),
            None,
        )
        if target is None:
            continue
        label = str(target.get("subject_name") or subject)
        sys_params = target.get("system_params") or {}
        subjects[subject] = {
            "label": label,
            "fields": fields,
            "checkout": str(sys_params.get("adapter") or subject),
            "config": {
                **{k: base_default[k] for k in COMMON_CONFIG_FIELDS},
                "subject_id": subject,
                "environment": environments.default_environment(subject),
                "name": f"{label} 单题验证",
                "cutoff": int(target.get("primary_cutoff") or 50),
                "system_params": {k: sys_params[k] for k in fields if k in sys_params},
            },
        }
    return subjects


def defaults(
    bench: Path | None = None,
    *,
    cache: Mapping[str, bool] | None = None,
    kit: Path | None = None,
) -> dict[str, Any]:
    """Return full workbench defaults payload for ``GET /api/defaults``."""
    subjects = deepcopy(subject_catalog(kit))
    if cache is not None:
        for spec in subjects.values():
            spec["config"]["cache"] = dict(cache)
    deployment: dict[str, Any] = {}
    if bench is not None:
        deployment["environments"] = environments.inventory(bench, kit_root=kit)
        for subject, spec in subjects.items():
            spec["config"]["environment"] = environments.default_environment(
                subject, bench, kit_root=kit
            )
            if subject in COMPETITOR_FIELDS:
                spec["revision"] = environments.checkout_revision(
                    Path(bench) / "env" / spec["checkout"]
                )
    return {
        **deployment,
        "config": subjects["agent_memory"]["config"],
        "default_workers": default_workers(),
        "samples": sampling.catalog(kit),
        "subjects": subjects,
        "memory_engines": mo.ENGINES,
        "memory_tree": mo.TREE,
        "memory_features": mo.FEATURES,
        "catalog_revision": mo.REFERENCE_REVISION,
        "parameters": {
            k: {"integer": f["type"] == "integer", "min": f["min"], "max": f["max"]}
            for k, f in mo.TREE_PARAMETERS.items()
            if f["type"] in ("integer", "number")
        },
    }


def _validate_endpoint(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("请填写有效的模型服务地址")
    val = raw.strip()
    parsed = urlsplit(val)
    bad = parsed.scheme not in {"http", "https"} or not parsed.hostname
    has_forbidden = bool(parsed.username or parsed.password) or "$" in val
    if bad or has_forbidden:
        raise ValueError("模型服务地址必须是无内嵌凭据的 HTTP(S) URL")
    return val.rstrip("/")


def _validate_positive_int(raw: Any, label: str, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise ValueError(f"{label} 必须是 {low} 至 {high} 之间的整数")
    return raw


def _validate_agent_memory_fields(
    cfg: dict[str, Any],
    raw: Mapping[str, Any],
    *,
    allow_local_sut: bool,
) -> None:
    cfg["engine"] = mo.validate_engine(raw.get("engine", mo.DEFAULT_ENGINE))
    access_mode = str(raw.get("access_mode") or "sdk")
    if access_mode not in ("sdk", "mcp"):
        raise ValueError("接入方式必须为 sdk 或 mcp")
    cfg["access_mode"] = access_mode
    cfg["backend_mode"] = store.validate_backend_mode(raw.get("backend_mode", "external"))
    cfg["sut_source"] = normalize_sut_source(raw.get("sut_source"), allow_local=allow_local_sut)
    cfg["workers"] = _validate_positive_int(raw.get("workers", 1), "并发数", 1, 64)
    for flag in ("infer", "rewrite"):
        val = raw.get(flag, False)
        if not isinstance(val, bool):
            raise ValueError(f"{flag} 必须是布尔值")
        cfg[flag] = val
    classifier = str(raw.get("classifier") or "keyword")
    if classifier not in ("keyword", "llm"):
        raise ValueError("记忆分类器必须为 keyword 或 llm")
    cfg["classifier"] = classifier
    ports = (("redis_port", 16483), ("es_port", 19200), ("milvus_port", 19539))
    for port_key, default_port in ports:
        cfg[port_key] = _validate_positive_int(raw.get(port_key, default_port), port_key, 1, 65535)
    cfg["overrides"] = mo.validate_overrides(raw.get("overrides") or {})
    if raw.get("sdk_profile") is not None:
        cfg["sdk_profile"] = sdk.validate(raw["sdk_profile"])
    if isinstance(raw.get("native_config"), Mapping):
        cfg["native_config"] = native.validate(dict(raw["native_config"]), "agent_memory")
    if isinstance(raw.get("canonical_profile"), Mapping):
        cfg["canonical_profile"] = dict(raw["canonical_profile"])


def config_from_json(
    payload: Any,
    bench: Path | None = None,
    *,
    allow_local_sut: bool = False,
    kit: Path | None = None,
) -> dict[str, Any]:
    """Validate and normalize a task configuration dictionary."""
    if not isinstance(payload, Mapping):
        raise ValueError("任务配置必须是对象")
    subject = str(payload.get("subject_id") or "agent_memory").strip()
    catalog_map = subject_catalog(kit)
    if subject not in catalog_map:
        raise ValueError(f"不支持的测试对象: {subject}")
    merged = {**deepcopy(catalog_map[subject]["config"]), **payload}
    name = str(merged.get("name") or "").strip()
    if not name or len(name) > 160 or any(ord(ch) < 32 for ch in name):
        raise ValueError("任务名称不能为空且长度不超过 160")
    default_env = environments.default_environment(subject, bench, kit_root=kit)
    cfg: dict[str, Any] = {
        "subject_id": subject,
        "name": name,
        "endpoint": _validate_endpoint(merged.get("endpoint")),
        "model": str(merged.get("model") or "").strip(),
        "max_tokens": _validate_positive_int(
            merged.get("max_tokens", 4096), "max_tokens", 1, 262144
        ),
        "cutoff": _validate_positive_int(merged.get("cutoff", 10), "cutoff", 1, 200),
        "sample": sampling.validate_sample(merged.get("sample", "one"), kit=kit),
        "cache": store.validate_cache(merged.get("cache", store.HISTORICAL_CACHE)),
        "cache_scope": store.validate_cache_scope(merged.get("cache_scope", "shared_ro")),
        "environment": environments.validate_environment(
            merged.get("environment") or default_env,
            subject,
            kit_root=kit,
        ),
    }
    if not cfg["model"]:
        raise ValueError("请填写模型名称")
    if subject == "agent_memory":
        _validate_agent_memory_fields(cfg, merged, allow_local_sut=allow_local_sut)
    else:
        raw_sp = merged.get("system_params") or {}
        if not isinstance(raw_sp, Mapping):
            raise ValueError("竞品 system_params 必须是对象")
        cfg["system_params"] = dict(raw_sp)
    return cfg


def validate_memory_config(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an Agent Memory configuration draft without persisting."""
    return config_from_json({**default_task_config(), **payload, "subject_id": "agent_memory"})
