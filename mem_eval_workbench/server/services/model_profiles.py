"""ModelProfile CRUD, validation, fingerprinting, and credential resolution."""

from __future__ import annotations

import os
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from mem_eval_workbench.server.errors import NotFoundError
from mem_eval_workbench.server.services.profile_store import (
    DEFAULT_EMBED_ENDPOINT,
    DEFAULT_EMBED_MODEL,
    DEFAULT_LLM_ENDPOINT,
    DEFAULT_LLM_MODEL,
    MODEL_PROFILE_SCHEMA_VERSION,
    atomic_write_json,
    canonical_sha256,
    effective_credential_env,
    file_lock,
    is_loopback_http_url,
    load_local_env_values,
    locate_daily_suite_path,
    now_iso,
    read_json_file,
    resolve_env_placeholder,
    validate_api_key_env,
    validate_http_url,
    validate_int_range,
    validate_non_empty_name,
    validate_num_range,
    validate_slug_id,
)


class ModelProfileNotFound(NotFoundError):
    """Raised when a requested ModelProfile ID does not exist."""


def _validate_llm_role(
    raw: Any,
    role_label: str,
    *,
    optional: bool = False,
) -> dict[str, Any] | None:
    if raw is None:
        if optional:
            return None
        raise ValueError(f"缺少模型角色 {role_label}")
    if not isinstance(raw, Mapping):
        raise ValueError(f"模型角色 {role_label} 必须是对象")
    model = validate_non_empty_name(raw.get("model"), f"{role_label}.model", 160)
    base_url = validate_http_url(
        raw.get("base_url") or raw.get("endpoint"), f"{role_label}.base_url"
    )
    max_tokens = validate_int_range(
        raw.get("max_tokens", 65536), f"{role_label}.max_tokens", 1, 262144
    )
    temperature = validate_num_range(
        raw.get("temperature", 0.0), f"{role_label}.temperature", 0.0, 2.0
    )
    thinking = raw.get("thinking_enabled", False)
    if not isinstance(thinking, bool):
        raise ValueError(f"{role_label}.thinking_enabled 必须是布尔值")
    reasoning = str(raw.get("reasoning_effort") or "").strip()
    if reasoning not in ("", "low", "medium", "high"):
        raise ValueError(f"{role_label}.reasoning_effort 仅支持空、low、medium、high")
    api_key_env = validate_api_key_env(raw.get("api_key_env", ""), f"{role_label}.api_key_env")
    rpm = validate_num_range(raw.get("rpm", 45.0), f"{role_label}.rpm", 0.0, 10000.0)
    timeout = validate_int_range(
        raw.get("attempt_timeout_seconds", 120),
        f"{role_label}.attempt_timeout_seconds",
        5,
        3600,
    )
    deadline = validate_int_range(
        raw.get("deadline_seconds", 245),
        f"{role_label}.deadline_seconds",
        5,
        7200,
    )
    return {
        "model": model,
        "base_url": base_url,
        "api_key_env": api_key_env,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "thinking_enabled": thinking,
        "reasoning_effort": reasoning,
        "rpm": rpm,
        "attempt_timeout_seconds": timeout,
        "deadline_seconds": deadline,
    }


def _validate_embedding_role(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("缺少模型角色 embedding")
    model = validate_non_empty_name(raw.get("model"), "embedding.model", 160)
    base_url = validate_http_url(raw.get("base_url") or raw.get("endpoint"), "embedding.base_url")
    dimensions = validate_int_range(raw.get("dimensions", 1024), "embedding.dimensions", 16, 16384)
    api_key_env = validate_api_key_env(raw.get("api_key_env", ""), "embedding.api_key_env")
    send_dims = raw.get("send_dimensions", False)
    if not isinstance(send_dims, bool):
        raise ValueError("embedding.send_dimensions 必须是布尔值")
    return {
        "model": model,
        "base_url": base_url,
        "api_key_env": api_key_env,
        "dimensions": dimensions,
        "send_dimensions": send_dims,
    }


def _validate_reranker_role(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {
            "enabled": False,
            "model": "",
            "base_url": "",
            "api_key_env": "",
            "dialect": "cohere",
        }
    if not isinstance(raw, Mapping):
        raise ValueError("模型角色 reranker 必须是对象")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("reranker.enabled 必须是布尔值")
    dialect = str(raw.get("dialect") or "cohere").strip()
    if dialect not in ("cohere", "jina", "openai", "tei", "dashscope"):
        raise ValueError("reranker.dialect 仅支持 cohere / jina / openai / tei / dashscope")
    api_key_env = validate_api_key_env(raw.get("api_key_env", ""), "reranker.api_key_env")
    if not enabled:
        model = str(raw.get("model") or "").strip()[:160]
        base_url = validate_http_url(
            raw.get("base_url") or "", "reranker.base_url", allow_empty=True
        )
        return {
            "enabled": False,
            "model": model,
            "base_url": base_url,
            "api_key_env": api_key_env,
            "dialect": dialect,
        }
    model = validate_non_empty_name(raw.get("model"), "reranker.model", 160)
    base_url = validate_http_url(raw.get("base_url"), "reranker.base_url")
    return {
        "enabled": True,
        "model": model,
        "base_url": base_url,
        "api_key_env": api_key_env,
        "dialect": dialect,
    }


def _llm_semantic(role: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if role is None:
        return None
    return {
        "model": role["model"],
        "max_tokens": role["max_tokens"],
        "temperature": role["temperature"],
        "thinking_enabled": role["thinking_enabled"],
        "reasoning_effort": role["reasoning_effort"],
    }


def _llm_transport(role: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if role is None:
        return None
    return {
        "base_url": role["base_url"],
        "api_key_env": role["api_key_env"],
        "rpm": role["rpm"],
        "attempt_timeout_seconds": role["attempt_timeout_seconds"],
        "deadline_seconds": role["deadline_seconds"],
    }


def compute_model_profile_fingerprints(roles: Mapping[str, Any]) -> dict[str, str]:
    """Compute decoupled semantic (SUT/Judge) and transport fingerprints."""
    reranker = roles.get("reranker") or {}
    sut_semantic = {
        "memory_llm": _llm_semantic(roles["memory_llm"]),
        "qa_llm": _llm_semantic(roles["qa_llm"]),
        "rewrite_llm": _llm_semantic(roles.get("rewrite_llm")),
        "embedding": {
            "model": roles["embedding"]["model"],
            "dimensions": roles["embedding"]["dimensions"],
            "send_dimensions": roles["embedding"].get("send_dimensions", False),
        },
        "reranker": (
            {
                "enabled": True,
                "model": reranker["model"],
                "dialect": reranker.get("dialect", "cohere"),
            }
            if reranker.get("enabled")
            else {"enabled": False}
        ),
    }
    judge_semantic = {"judge_llm": _llm_semantic(roles["judge_llm"])}
    transport = {
        "memory_llm": _llm_transport(roles["memory_llm"]),
        "qa_llm": _llm_transport(roles["qa_llm"]),
        "judge_llm": _llm_transport(roles["judge_llm"]),
        "rewrite_llm": _llm_transport(roles.get("rewrite_llm")),
        "embedding": {
            "base_url": roles["embedding"]["base_url"],
            "api_key_env": roles["embedding"]["api_key_env"],
        },
        "reranker": {
            "enabled": bool(reranker.get("enabled")),
            "base_url": reranker.get("base_url", ""),
            "api_key_env": reranker.get("api_key_env", ""),
        },
    }
    return {
        "sut_model_fingerprint": canonical_sha256(sut_semantic),
        "judge_model_fingerprint": canonical_sha256(judge_semantic),
        "transport_fingerprint": canonical_sha256(transport),
    }


def validate_model_profile(
    payload: Mapping[str, Any],
    *,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize a ModelProfile payload."""
    if not isinstance(payload, Mapping):
        raise ValueError("模型预设必须是对象")
    pid = validate_slug_id(
        profile_id or payload.get("id") or f"mp-{uuid4().hex[:10]}", "模型预设 ID"
    )
    name = validate_non_empty_name(payload.get("name"), "模型预设名称", 160)
    description = str(payload.get("description") or "").strip()[:400]
    raw_roles = payload.get("roles")
    if not isinstance(raw_roles, Mapping):
        raise ValueError("模型预设缺少 roles 角色配置")
    memory_llm = _validate_llm_role(raw_roles.get("memory_llm"), "memory_llm")
    qa_llm = _validate_llm_role(raw_roles.get("qa_llm") or raw_roles.get("memory_llm"), "qa_llm")
    judge_llm = _validate_llm_role(
        raw_roles.get("judge_llm") or raw_roles.get("memory_llm"), "judge_llm"
    )
    rewrite_llm = _validate_llm_role(raw_roles.get("rewrite_llm"), "rewrite_llm", optional=True)
    embedding = _validate_embedding_role(raw_roles.get("embedding"))
    reranker = _validate_reranker_role(raw_roles.get("reranker"))
    roles: dict[str, Any] = {
        "memory_llm": memory_llm,
        "qa_llm": qa_llm,
        "judge_llm": judge_llm,
        "rewrite_llm": rewrite_llm,
        "embedding": embedding,
        "reranker": reranker,
    }
    fps = compute_model_profile_fingerprints(roles)
    return {
        "schema_version": MODEL_PROFILE_SCHEMA_VERSION,
        "id": pid,
        "name": name,
        "description": description,
        "roles": roles,
        **fps,
    }


def _default_model_profile_doc(
    kit: Path | None = None,
    bench: Path | None = None,
) -> dict[str, Any]:
    env_map = dict(os.environ)
    env_map.update(load_local_env_values(kit=kit, bench=bench, base_env=env_map))
    suite_path = locate_daily_suite_path(kit)
    suite_defaults: dict[str, Any] = {}
    if suite_path.is_file():
        loaded = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
        suite_defaults = loaded.get("defaults") or {}
    llm_cfg = suite_defaults.get("llm") or {}
    emb_cfg = suite_defaults.get("embedding") or {}
    model = resolve_env_placeholder(llm_cfg.get("model"), DEFAULT_LLM_MODEL, env_map)
    endpoint = resolve_env_placeholder(llm_cfg.get("endpoint"), DEFAULT_LLM_ENDPOINT, env_map)
    judge_model = env_map.get("ANSWER_JUDGE_MODEL") or model
    judge_url = env_map.get("JUDGE_BASE_URL") or endpoint
    embed_model = resolve_env_placeholder(emb_cfg.get("model"), DEFAULT_EMBED_MODEL, env_map)
    embed_url = resolve_env_placeholder(emb_cfg.get("endpoint"), DEFAULT_EMBED_ENDPOINT, env_map)
    embed_dim = int(env_map.get("MINI8_EMBED_DIMENSIONS") or emb_cfg.get("dimensions") or 1024)
    role_base = {
        "model": model,
        "base_url": endpoint,
        "api_key_env": "API_KEY",
        "max_tokens": int(llm_cfg.get("max_tokens") or 65536),
        "temperature": float(llm_cfg.get("temperature") or 0.0),
        "thinking_enabled": bool(llm_cfg.get("thinking_enabled", False)),
        "reasoning_effort": str(llm_cfg.get("reasoning_effort") or ""),
        "rpm": float(resolve_env_placeholder(llm_cfg.get("rpm"), "45", env_map)),
        "attempt_timeout_seconds": int(
            resolve_env_placeholder(llm_cfg.get("attempt_timeout_seconds"), "120", env_map)
        ),
        "deadline_seconds": int(
            resolve_env_placeholder(llm_cfg.get("deadline_seconds"), "245", env_map)
        ),
    }
    validated = validate_model_profile(
        {
            "id": "default",
            "name": "默认日评模型组合",
            "description": "与当前日评套件保持一致的默认模型角色预设",
            "roles": {
                "memory_llm": dict(role_base),
                "qa_llm": dict(role_base),
                "judge_llm": {
                    **role_base,
                    "model": judge_model,
                    "base_url": judge_url,
                    "api_key_env": "JUDGE_API_KEY",
                },
                "rewrite_llm": None,
                "embedding": {
                    "model": embed_model,
                    "base_url": embed_url,
                    "api_key_env": "EMBED_API_KEY",
                    "dimensions": embed_dim,
                    "send_dimensions": False,
                },
                "reranker": {
                    "enabled": False,
                    "model": "",
                    "base_url": "",
                    "api_key_env": "",
                    "dialect": "cohere",
                },
            },
        },
        profile_id="default",
    )
    validated.update(
        {
            "is_builtin": True,
            "read_only": False,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "created_by": "system",
        }
    )
    return validated


def _model_profiles_file(root: Path) -> Path:
    return Path(root) / "model-profiles.json"


def _load_model_profiles_unlocked(
    root: Path,
    *,
    kit: Path | None = None,
    bench: Path | None = None,
) -> list[dict[str, Any]]:
    path = _model_profiles_file(root)
    if path.is_file():
        try:
            raw = read_json_file(path)
            if isinstance(raw, list) and raw:
                return raw
        except (OSError, ValueError):
            pass
    default_doc = _default_model_profile_doc(kit=kit, bench=bench)
    atomic_write_json(path, [default_doc])
    return [default_doc]


def list_model_profiles(
    root: Path,
    *,
    kit: Path | None = None,
    bench: Path | None = None,
) -> list[dict[str, Any]]:
    """Return all saved ModelProfiles (auto-seeding the default profile)."""
    with file_lock(Path(root) / ".model-profiles.lock"):
        return _load_model_profiles_unlocked(root, kit=kit, bench=bench)


def get_model_profile(
    root: Path,
    profile_id: str,
    *,
    kit: Path | None = None,
    bench: Path | None = None,
) -> dict[str, Any]:
    """Fetch a single ModelProfile by ID or raise ``ModelProfileNotFound``."""
    pid = validate_slug_id(profile_id, "模型预设 ID")
    for item in list_model_profiles(root, kit=kit, bench=bench):
        if item.get("id") == pid:
            return deepcopy(item)
    raise ModelProfileNotFound(f"未找到模型预设 {pid}")


@dataclass(frozen=True)
class ModelProfileSaveOptions:
    """Optional contextual options for ``save_model_profile``."""

    profile_id: str | None = None
    kit: Path | None = None
    bench: Path | None = None
    created_by: str = ""


def save_model_profile(
    root: Path,
    payload: Mapping[str, Any],
    options: ModelProfileSaveOptions | None = None,
) -> dict[str, Any]:
    """Create or update a ModelProfile atomically."""
    opts = options or ModelProfileSaveOptions()
    validated = validate_model_profile(payload, profile_id=opts.profile_id)
    now = now_iso()
    with file_lock(Path(root) / ".model-profiles.lock"):
        items = _load_model_profiles_unlocked(root, kit=opts.kit, bench=opts.bench)
        existing = next((it for it in items if it.get("id") == validated["id"]), None)
        record = {
            **validated,
            "is_builtin": bool(existing.get("is_builtin", False)) if existing else False,
            "read_only": False,
            "created_at": existing.get("created_at", now) if existing else now,
            "updated_at": now,
            "created_by": existing.get("created_by", opts.created_by)
            if existing
            else opts.created_by,
        }
        updated = [record if it.get("id") == record["id"] else it for it in items]
        if existing is None:
            updated.append(record)
        atomic_write_json(_model_profiles_file(root), updated)
    return record


def delete_model_profile(
    root: Path,
    profile_id: str,
    *,
    kit: Path | None = None,
    bench: Path | None = None,
) -> dict[str, Any]:
    """Delete a non-builtin ModelProfile by ID."""
    pid = validate_slug_id(profile_id, "模型预设 ID")
    with file_lock(Path(root) / ".model-profiles.lock"):
        items = _load_model_profiles_unlocked(root, kit=kit, bench=bench)
        target = next((it for it in items if it.get("id") == pid), None)
        if target is None:
            raise ModelProfileNotFound(f"未找到模型预设 {pid}")
        if target.get("is_builtin") or pid == "default":
            raise ValueError("内置默认模型预设不可删除")
        remaining = [it for it in items if it.get("id") != pid]
        atomic_write_json(_model_profiles_file(root), remaining)
    return {"deleted": True, "id": pid}


def resolve_model_profile_credentials(
    model_profile: Mapping[str, Any],
    *,
    fallback_credential: str = "",
    service_keys: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Resolve runtime API keys for each model role from service_keys / env / fallback."""
    env_map = env if env is not None else os.environ
    keys = service_keys or {}
    roles = model_profile["roles"]

    def _pick(role: Mapping[str, Any] | None, explicit_keys: tuple[str, ...], fallback: str) -> str:
        for k in explicit_keys:
            if keys.get(k):
                return str(keys[k])
        if role:
            env_name = str(role.get("api_key_env") or "").strip()
            if env_name and env_map.get(env_name):
                return str(env_map[env_name])
            if is_loopback_http_url(str(role.get("base_url") or "")):
                return "ollama"
        return fallback

    api_key = _pick(roles.get("memory_llm"), ("api_key",), fallback_credential)
    qa_key = _pick(roles.get("qa_llm"), ("qa_api_key", "api_key"), api_key)
    judge_key = _pick(roles.get("judge_llm"), ("judge_api_key", "api_key"), api_key)
    embed_key = _pick(roles.get("embedding"), ("embedding_api_key", "embedding"), "ollama")
    rerank_key = _pick(roles.get("reranker"), ("reranker_api_key", "reranker"), "")
    return {
        "api_key": api_key,
        "qa_api_key": qa_key,
        "judge_api_key": judge_key,
        "embedding_api_key": embed_key,
        "reranker_api_key": rerank_key,
    }


def resolve_model_profile_credentials_with_local_env(
    model_profile: Mapping[str, Any],
    *,
    kit: Path | None = None,
    bench: Path | None = None,
    fallback_credential: str = "",
    service_keys: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Resolve model credentials combining process env with local.env defaults."""
    env_map = effective_credential_env(kit=kit, bench=bench)
    return resolve_model_profile_credentials(
        model_profile,
        fallback_credential=fallback_credential,
        service_keys=service_keys,
        env=env_map,
    )
