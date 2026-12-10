"""Orthogonal System Profile & Model Profile stores and 4-dimension launch assembly.

Separates pure method configuration (SystemProfile) from model roles and endpoints
(ModelProfile), dataset selection, and runtime execution parameters so profiles can
be versioned, diffed, reused across single runs and multi-profile suites, and bound
without leaking deployment/transport fields into method fingerprints.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from . import console_environment as environments
from . import console_sdk_profile as sdk
from . import native_profiles as native
from . import sut_source
from .memory_overrides import (
    DEFAULT_ENGINE,
    active_overrides,
    validate_engine,
    validate_overrides,
)

PROFILE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_SUITE_PATH = Path(__file__).resolve().parents[3] / "local-mini8/daily_suite.yml"

FORBIDDEN_SYSTEM_METHOD_KEYS = frozenset({
    "sut_source",
    "sample",
    "endpoint",
    "base_url",
    "api_key",
    "api_key_env",
    "redis_port",
    "es_port",
    "milvus_port",
    "workers",
    "cache",
    "cache_scope",
    "backend_mode",
    "environment",
})

MODEL_PROFILE_SCHEMA_VERSION = 1
SYSTEM_PROFILE_SCHEMA_VERSION = 1
MAX_PROFILE_HISTORY = 10

_COMPETITOR_FIELDS = {
    "resurface": {
        "batch_size": ("写入批大小", 1, 256),
        "embed_max_concurrency": ("向量请求并发数", 1, 256),
        "rerank_enabled": ("启用重排",),
        "stem_english": ("英语词干提取",),
        "neighbour_candidates": ("召回相邻片段",),
    },
    "mnemotree": {
        "batch_size": ("写入批大小", 1, 256),
        "chunk_size": ("分块大小", 1, 65536),
        "chunk_overlap": ("分块重叠长度", 0, 65535),
    },
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical_sha256(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
        tmp_name = handle.name
    os.replace(tmp_name, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _validate_slug_id(raw: Any, label: str = "ID") -> str:
    if not isinstance(raw, str) or not PROFILE_ID_RE.fullmatch(raw.strip()):
        raise ValueError(f"无效的 {label}（仅允许字母、数字、点、下划线和连字符，长度 1-64）")
    return raw.strip()


def _validate_http_url(raw: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{label} 必须是字符串")
    text = raw.strip().rstrip("/")
    if not text:
        if allow_empty:
            return ""
        raise ValueError(f"{label} 不能为空")
    if len(text) > 240 or any(ord(c) < 32 for c in text) or "$" in text:
        raise ValueError(f"{label} 包含非法字符")
    parsed = urlsplit(text)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{label} 必须是无凭据、无查询参数的 HTTP(S) 地址")
    return text


def _validate_api_key_env(raw: Any, label: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{label} 必须是环境变量名字符串")
    text = raw.strip()
    if not text:
        return ""
    if text.lower().startswith(("sk-", "ak-", "bearer ")):
        raise ValueError(f"{label} 禁止保存明文 API Key，请填写服务端环境变量名（如 CONSOLE_DEFAULT_API_KEY）")
    if not ENV_VAR_RE.fullmatch(text):
        raise ValueError(f"{label} 必须是合法的大写环境变量名（如 API_KEY、JUDGE_API_KEY）")
    return text


def _validate_non_empty_name(raw: Any, label: str, max_len: int = 160) -> str:
    if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > max_len or any(ord(c) < 32 for c in raw):
        raise ValueError(f"无效的 {label}")
    return raw.strip()


def _validate_int_range(raw: Any, label: str, low: int, high: int) -> int:
    if type(raw) is not int or not (low <= raw <= high):
        raise ValueError(f"{label} 必须是 {low} 至 {high} 的整数")
    return raw


def _validate_num_range(raw: Any, label: str, low: float, high: float) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        raise ValueError(f"{label} 必须是有效数值")
    val = float(raw)
    if not (low <= val <= high):
        raise ValueError(f"{label} 必须在 {low} 至 {high} 范围内")
    return val


# ---------------------------------------------------------------------------
# Model Profile (5 roles + optional rewrite_llm; semantic vs transport split)
# ---------------------------------------------------------------------------

def _validate_llm_role(raw: Any, role_label: str, *, optional: bool = False) -> dict[str, Any] | None:
    if raw is None or (optional and raw == {}):
        if optional:
            return None
        raise ValueError(f"缺少 {role_label} 配置")
    if not isinstance(raw, Mapping):
        raise ValueError(f"{role_label} 必须是对象")
    model = str(raw.get("model") or "").strip()
    base_url = _validate_http_url(raw.get("base_url", ""), f"{role_label}.base_url", allow_empty=optional and not model)
    if optional and not model and not base_url:
        return None
    if not model or len(model) > 200 or any(ord(c) < 32 for c in model) or "$" in model:
        raise ValueError(f"{role_label}.model 无效")
    if not base_url:
        raise ValueError(f"{role_label}.base_url 不能为空")
    max_tokens = _validate_int_range(raw.get("max_tokens", 65536), f"{role_label}.max_tokens", 1, 131072)
    temperature = _validate_num_range(raw.get("temperature", 0.0), f"{role_label}.temperature", 0.0, 2.0)
    thinking = raw.get("thinking_enabled", False)
    if type(thinking) is not bool:
        raise ValueError(f"{role_label}.thinking_enabled 必须是布尔值")
    reasoning_effort = str(raw.get("reasoning_effort") or "").strip()
    if len(reasoning_effort) > 32 or any(ord(c) < 32 for c in reasoning_effort):
        raise ValueError(f"{role_label}.reasoning_effort 无效")
    rpm = _validate_num_range(raw.get("rpm", 45.0), f"{role_label}.rpm", 1.0, 10000.0)
    timeout_s = _validate_num_range(raw.get("timeout_seconds", 180.0), f"{role_label}.timeout_seconds", 5.0, 7200.0)
    ssl_verify = raw.get("ssl_verify", False)
    if type(ssl_verify) is not bool:
        raise ValueError(f"{role_label}.ssl_verify 必须是布尔值")
    api_key_env = _validate_api_key_env(raw.get("api_key_env", ""), f"{role_label}.api_key_env")
    return {
        # Semantic fields (affect method_fingerprint / judge_model_fingerprint)
        "model": model,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "thinking_enabled": thinking,
        "reasoning_effort": reasoning_effort,
        # Transport/ops fields (affect deployment_fingerprint only)
        "base_url": base_url,
        "api_key_env": api_key_env,
        "rpm": rpm,
        "timeout_seconds": timeout_s,
        "ssl_verify": ssl_verify,
    }


def _validate_embedding_role(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("embedding 角色必须是对象")
    model = _validate_non_empty_name(raw.get("model"), "embedding.model", 200)
    if "$" in model:
        raise ValueError("embedding.model 包含非法字符")
    base_url = _validate_http_url(raw.get("base_url", ""), "embedding.base_url")
    dimensions = _validate_int_range(raw.get("dimensions", 1024), "embedding.dimensions", 1, 16384)
    max_batch = _validate_int_range(raw.get("max_batch", 64), "embedding.max_batch", 1, 2048)
    timeout_s = _validate_num_range(raw.get("timeout_seconds", 120.0), "embedding.timeout_seconds", 5.0, 3600.0)
    ssl_verify = raw.get("ssl_verify", False)
    if type(ssl_verify) is not bool:
        raise ValueError("embedding.ssl_verify 必须是布尔值")
    api_key_env = _validate_api_key_env(raw.get("api_key_env", ""), "embedding.api_key_env")
    return {
        "model": model,
        "dimensions": dimensions,
        "max_batch": max_batch,
        "base_url": base_url,
        "api_key_env": api_key_env,
        "timeout_seconds": timeout_s,
        "ssl_verify": ssl_verify,
    }


def _validate_reranker_role(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {
            "enabled": False,
            "model": "",
            "dialect": "cohere",
            "base_url": "",
            "api_key_env": "",
            "timeout_seconds": 120.0,
            "ssl_verify": False,
        }
    if not isinstance(raw, Mapping):
        raise ValueError("reranker 角色必须是对象")
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("reranker.enabled 必须是布尔值")
    model = str(raw.get("model") or "").strip()
    base_url = _validate_http_url(raw.get("base_url", ""), "reranker.base_url", allow_empty=not enabled)
    if enabled and not model:
        raise ValueError("启用 reranker 时必须填写 model")
    if model and (len(model) > 200 or any(ord(c) < 32 for c in model) or "$" in model):
        raise ValueError("reranker.model 无效")
    dialect = str(raw.get("dialect") or "cohere").strip()
    if dialect not in {"cohere", "dashscope"}:
        raise ValueError("reranker.dialect 仅支持 cohere 或 dashscope")
    timeout_s = _validate_num_range(raw.get("timeout_seconds", 120.0), "reranker.timeout_seconds", 5.0, 3600.0)
    ssl_verify = raw.get("ssl_verify", False)
    if type(ssl_verify) is not bool:
        raise ValueError("reranker.ssl_verify 必须是布尔值")
    api_key_env = _validate_api_key_env(raw.get("api_key_env", ""), "reranker.api_key_env")
    return {
        "enabled": enabled,
        "model": model,
        "dialect": dialect,
        "base_url": base_url,
        "api_key_env": api_key_env,
        "timeout_seconds": timeout_s,
        "ssl_verify": ssl_verify,
    }


def _llm_semantic(role: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not role:
        return None
    return {
        "model": role["model"],
        "max_tokens": role["max_tokens"],
        "temperature": role["temperature"],
        "thinking_enabled": role["thinking_enabled"],
        "reasoning_effort": role["reasoning_effort"],
    }


def _llm_transport(role: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not role:
        return None
    return {
        "base_url": role["base_url"],
        "api_key_env": role["api_key_env"],
        "rpm": role["rpm"],
        "timeout_seconds": role["timeout_seconds"],
        "ssl_verify": role["ssl_verify"],
    }


def compute_model_profile_fingerprints(roles: Mapping[str, Any]) -> dict[str, str]:
    """Compute orthogonal SUT-model, Judge-model, and transport deployment fingerprints."""
    sut_semantic = {
        "construction_llm": _llm_semantic(roles["construction_llm"]),
        "qa_llm": _llm_semantic(roles["qa_llm"]),
        "rewrite_llm": _llm_semantic(roles.get("rewrite_llm")),
        "embedding": {
            "model": roles["embedding"]["model"],
            "dimensions": roles["embedding"]["dimensions"],
        },
        "reranker": (
            {"enabled": True, "model": roles["reranker"]["model"], "dialect": roles["reranker"]["dialect"]}
            if roles["reranker"].get("enabled")
            else {"enabled": False}
        ),
    }
    judge_semantic = _llm_semantic(roles["judge_llm"])
    transport = {
        "construction_llm": _llm_transport(roles["construction_llm"]),
        "qa_llm": _llm_transport(roles["qa_llm"]),
        "judge_llm": _llm_transport(roles["judge_llm"]),
        "rewrite_llm": _llm_transport(roles.get("rewrite_llm")),
        "embedding": {
            "base_url": roles["embedding"]["base_url"],
            "api_key_env": roles["embedding"]["api_key_env"],
            "max_batch": roles["embedding"]["max_batch"],
            "timeout_seconds": roles["embedding"]["timeout_seconds"],
            "ssl_verify": roles["embedding"]["ssl_verify"],
        },
        "reranker": {
            "base_url": roles["reranker"]["base_url"],
            "api_key_env": roles["reranker"]["api_key_env"],
            "timeout_seconds": roles["reranker"]["timeout_seconds"],
            "ssl_verify": roles["reranker"]["ssl_verify"],
        },
    }
    return {
        "sut_model_fingerprint": _canonical_sha256(sut_semantic),
        "judge_model_fingerprint": _canonical_sha256(judge_semantic),
        "deployment_fingerprint": _canonical_sha256(transport),
    }


def validate_model_profile(payload: Mapping[str, Any], *, profile_id: str | None = None) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("模型预设必须是对象")
    pid = _validate_slug_id(profile_id or payload.get("id") or f"mp-{uuid4().hex[:8]}", "模型预设 ID")
    name = _validate_non_empty_name(payload.get("name"), "模型预设名称", 120)
    description = str(payload.get("description") or "").strip()[:300]
    raw_roles = payload.get("roles") if isinstance(payload.get("roles"), Mapping) else payload
    construction = _validate_llm_role(raw_roles.get("construction_llm"), "construction_llm")
    qa = _validate_llm_role(raw_roles.get("qa_llm") or construction, "qa_llm")
    judge = _validate_llm_role(raw_roles.get("judge_llm") or qa, "judge_llm")
    rewrite = _validate_llm_role(raw_roles.get("rewrite_llm"), "rewrite_llm", optional=True)
    embedding = _validate_embedding_role(raw_roles.get("embedding"))
    reranker = _validate_reranker_role(raw_roles.get("reranker"))
    roles: dict[str, Any] = {
        "construction_llm": construction,
        "qa_llm": qa,
        "judge_llm": judge,
        "embedding": embedding,
        "reranker": reranker,
    }
    if rewrite is not None:
        roles["rewrite_llm"] = rewrite
    fps = compute_model_profile_fingerprints(roles)
    return {
        "schema_version": MODEL_PROFILE_SCHEMA_VERSION,
        "id": pid,
        "name": name,
        "description": description,
        "is_default": bool(payload.get("is_default", False)),
        "roles": roles,
        **fps,
    }


def _is_loopback_http_url(url: str) -> bool:
    host = (urlsplit(url.strip()).hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def locate_local_env(kit: Path | None = None, bench: Path | None = None) -> Path | None:
    """Locate the active `local.env`, preferring the bench's canonical kit over a console-only checkout."""
    candidates: list[Path] = []
    if bench is not None:
        candidates.append(Path(bench) / "mem_test_kit" / "local-mini8" / "local.env")
    if kit is not None:
        candidates.append(Path(kit) / "local-mini8" / "local.env")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _parse_local_env_file(path: Path, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Parse simple shell KEY=VALUE / export KEY=VALUE assignments without executing commands."""
    resolved_env: dict[str, str] = dict(base_env) if base_env is not None else dict(os.environ)
    parsed: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return parsed
    var_ref_re = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}|\$([A-Za-z_][A-Za-z0-9_]*)")
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not ENV_VAR_RE.fullmatch(key):
            continue
        val = raw_val.strip()
        if not val:
            parsed[key] = ""
            resolved_env[key] = ""
            continue
        if val[0] in {'"', "'"}:
            quote = val[0]
            end = -1
            escaped = False
            for idx in range(1, len(val)):
                ch = val[idx]
                if quote == '"' and ch == "\\" and not escaped:
                    escaped = True
                    continue
                if ch == quote and not escaped:
                    end = idx
                    break
                escaped = False
            raw_inner = val[1:end] if end != -1 else val[1:]
            allow_expand = quote == '"'
        else:
            raw_inner = val.split("#", 1)[0].strip()
            allow_expand = True
        if allow_expand:
            def _sub(match: re.Match[str]) -> str:
                if match.group(1):
                    name = match.group(1)
                    default = match.group(2) or ""
                    cur = resolved_env.get(name, "").strip()
                    return cur if cur else default
                return resolved_env.get(match.group(3), "")

            expanded = var_ref_re.sub(_sub, raw_inner)
        else:
            expanded = raw_inner
        if "$(" in expanded or "`" in expanded:
            continue
        parsed[key] = expanded
        resolved_env[key] = expanded
    return parsed


def load_local_env_values(
    kit: Path | None = None,
    bench: Path | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    path = locate_local_env(kit, bench)
    if path is None:
        return {}
    return _parse_local_env_file(path, base_env=base_env)


def effective_credential_env(
    base_env: Mapping[str, str] | None = None,
    *,
    kit: Path | None = None,
    bench: Path | None = None,
) -> dict[str, str]:
    """Merge `local.env` defaults underneath process environment so runtime keys stay resolvable."""
    env = dict(os.environ if base_env is None else base_env)
    file_vals = load_local_env_values(kit, bench, base_env=env)
    merged = dict(file_vals)
    merged.update(
        {
            k: v
            for k, v in env.items()
            if str(v).strip() and "$(" not in str(v) and "`" not in str(v)
        }
    )
    return merged


def _resolve_env_placeholder(raw: Any, fallback: str, env: Mapping[str, str] | None = None) -> str:
    if not isinstance(raw, str):
        return str(raw) if raw is not None else fallback
    m = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}", raw.strip())
    if not m:
        return raw.strip() or fallback
    lookup = os.environ if env is None else env
    val = str(lookup.get(m.group(1), "")).strip()
    if val and "$" not in val:
        return val
    return (m.group(2) or "").strip() or fallback


def _default_model_profile_doc(kit: Path | None = None, bench: Path | None = None) -> dict[str, Any]:
    suite_path = (Path(kit) / "local-mini8/daily_suite.yml") if kit else _SUITE_PATH
    suite = yaml.safe_load(suite_path.read_text(encoding="utf-8")) if suite_path.is_file() else {}
    defaults = suite.get("defaults") or {}
    llm_d = defaults.get("llm") or {}
    emb_d = defaults.get("embedding") or {}
    env_map = effective_credential_env(os.environ, kit=kit, bench=bench)
    llm_model = _resolve_env_placeholder(llm_d.get("model"), "DeepSeek-V4.1-Flash-1017", env_map)
    llm_url = _resolve_env_placeholder(llm_d.get("endpoint"), "https://113.46.219.251/v1", env_map)
    llm_max_tokens = int(llm_d.get("max_tokens", 65536))
    llm_temp = float(llm_d.get("temperature", 0.0))
    llm_rpm = float(_resolve_env_placeholder(llm_d.get("rpm"), "45", env_map))
    emb_model = _resolve_env_placeholder(emb_d.get("model"), "bge-m3:567m", env_map)
    emb_url = _resolve_env_placeholder(emb_d.get("endpoint"), "http://127.0.0.1:11434/v1", env_map)
    emb_dim = int(emb_d.get("dimensions", 1024))
    emb_key_env = "EMBED_API_KEY" if (env_map.get("EMBED_API_KEY") or not _is_loopback_http_url(emb_url)) else ""
    base_llm = {
        "model": llm_model,
        "base_url": llm_url,
        "api_key_env": "CONSOLE_DEFAULT_API_KEY",
        "max_tokens": llm_max_tokens,
        "temperature": llm_temp,
        "thinking_enabled": bool(llm_d.get("thinking_enabled", False)),
        "reasoning_effort": str(llm_d.get("reasoning_effort") or ""),
        "rpm": llm_rpm,
        "timeout_seconds": 180.0,
        "ssl_verify": False,
    }
    doc = validate_model_profile(
        {
            "id": "default",
            "name": f"默认日评模型组 ({llm_model})",
            "description": "自动从 daily_suite.yml 初始化的默认模型预设，写入/问答/判分共用主模型。",
            "is_default": True,
            "roles": {
                "construction_llm": dict(base_llm),
                "qa_llm": dict(base_llm),
                "judge_llm": dict(base_llm),
                "embedding": {
                    "model": emb_model,
                    "base_url": emb_url,
                    "api_key_env": emb_key_env,
                    "dimensions": emb_dim,
                    "max_batch": 64,
                    "timeout_seconds": 120.0,
                    "ssl_verify": False,
                },
                "reranker": {
                    "enabled": False,
                    "model": "",
                    "base_url": "",
                    "api_key_env": "",
                    "dialect": "cohere",
                    "timeout_seconds": 120.0,
                    "ssl_verify": False,
                },
            },
        },
        profile_id="default",
    )
    ts = _now_iso()
    doc["created"] = ts
    doc["updated"] = ts
    return doc


def _model_profiles_file(root: Path) -> Path:
    return Path(root) / "model-profiles.json"


def _load_model_profiles_unlocked(
    root: Path,
    kit: Path | None = None,
    bench: Path | None = None,
) -> dict[str, dict[str, Any]]:
    path = _model_profiles_file(root)
    if path.is_file():
        try:
            raw = _read_json(path)
            if isinstance(raw, dict) and isinstance(raw.get("profiles"), dict) and raw["profiles"]:
                return dict(raw["profiles"])
        except (OSError, ValueError):
            pass
    default_doc = _default_model_profile_doc(kit, bench=bench)
    profiles = {default_doc["id"]: default_doc}
    _write_json_atomic(path, {"schema_version": MODEL_PROFILE_SCHEMA_VERSION, "profiles": profiles})
    return profiles


def list_model_profiles(
    root: Path,
    kit: Path | None = None,
    *,
    bench: Path | None = None,
) -> list[dict[str, Any]]:
    root = Path(root)
    with _file_lock(root / ".model-profiles.lock"):
        profiles = _load_model_profiles_unlocked(root, kit, bench=bench)
    items = list(profiles.values())
    items.sort(key=lambda item: (not bool(item.get("is_default")), str(item.get("name") or ""), str(item.get("id") or "")))
    return items


class ModelProfileNotFound(FileNotFoundError):
    """The referenced model profile was removed from the workbench."""


def get_model_profile(
    root: Path,
    profile_id: str,
    kit: Path | None = None,
    *,
    bench: Path | None = None,
) -> dict[str, Any]:
    pid = _validate_slug_id(profile_id, "模型预设 ID")
    root = Path(root)
    with _file_lock(root / ".model-profiles.lock"):
        profiles = _load_model_profiles_unlocked(root, kit, bench=bench)
        if pid not in profiles:
            raise ModelProfileNotFound(f"LLM · preferred_model_profile_id 引用的模型预设 {pid} 不存在")
        return deepcopy(profiles[pid])


def save_model_profile(
    root: Path,
    payload: Mapping[str, Any],
    *,
    profile_id: str | None = None,
    kit: Path | None = None,
    bench: Path | None = None,
    created_by: str = "",
) -> dict[str, Any]:
    root = Path(root)
    validated = validate_model_profile(payload, profile_id=profile_id)
    pid = validated["id"]
    with _file_lock(root / ".model-profiles.lock"):
        profiles = _load_model_profiles_unlocked(root, kit, bench=bench)
        existing = profiles.get(pid)
        now = _now_iso()
        validated["created"] = existing.get("created", now) if existing else now
        validated["updated"] = now
        validated["created_by"] = (existing.get("created_by") if existing else created_by) or created_by
        if validated["is_default"]:
            for other in profiles.values():
                other["is_default"] = False
        elif not any(item.get("is_default") for k, item in profiles.items() if k != pid):
            validated["is_default"] = True
        profiles[pid] = validated
        _write_json_atomic(_model_profiles_file(root), {"schema_version": MODEL_PROFILE_SCHEMA_VERSION, "profiles": profiles})
    return deepcopy(validated)


def delete_model_profile(
    root: Path,
    profile_id: str,
    kit: Path | None = None,
    *,
    bench: Path | None = None,
) -> dict[str, Any]:
    pid = _validate_slug_id(profile_id, "模型预设 ID")
    root = Path(root)
    with _file_lock(root / ".system-profiles.lock"), _file_lock(root / ".model-profiles.lock"):
        profiles = _load_model_profiles_unlocked(root, kit, bench=bench)
        if pid not in profiles:
            raise FileNotFoundError(f"模型预设不存在: {pid}")
        if len(profiles) <= 1:
            raise ValueError("至少需要保留一个模型预设")
        for path in _system_profiles_dir(root).glob("*.json"):
            plan = _read_json(path)
            if plan.get("preferred_model_profile_id") == pid:
                raise ValueError(f"模型预设正在被记忆方案「{plan['name']}」使用")
        removed = profiles.pop(pid)
        if removed.get("is_default"):
            next_default = next(iter(profiles.values()))
            next_default["is_default"] = True
        _write_json_atomic(_model_profiles_file(root), {"schema_version": MODEL_PROFILE_SCHEMA_VERSION, "profiles": profiles})
    return {"deleted": True, "id": pid}


def resolve_model_profile_credentials(
    model_profile: Mapping[str, Any],
    env: Mapping[str, str],
    *,
    fallback_credential: str = "",
    ephemeral_keys: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Resolve runtime API keys server-side without ever persisting secrets to disk."""
    ephemeral = ephemeral_keys or {}
    roles = model_profile.get("roles") or {}

    def _pick(role_key: str, override_keys: tuple[str, ...], *, allow_fallback: bool) -> str:
        for override_key in override_keys:
            if str(ephemeral.get(override_key) or "").strip():
                return str(ephemeral[override_key]).strip()
        role = roles.get(role_key) or {}
        env_name = str(role.get("api_key_env") or "").strip()
        if env_name and str(env.get(env_name) or "").strip():
            return str(env[env_name]).strip()
        if allow_fallback and fallback_credential:
            return fallback_credential
        return ""

    main_key = _pick("construction_llm", ("api_key",), allow_fallback=True)
    qa_key = _pick("qa_llm", ("qa_api_key",), allow_fallback=False) or main_key
    judge_key = _pick("judge_llm", ("judge_api_key",), allow_fallback=False) or main_key
    embed_key = _pick("embedding", ("embedding_api_key", "embedding"), allow_fallback=False) or "no-auth"
    rerank_key = _pick("reranker", ("reranker_api_key", "reranker"), allow_fallback=False) or "no-auth"
    return {
        "api_key": main_key,
        "qa_api_key": qa_key,
        "judge_api_key": judge_key,
        "embedding_api_key": embed_key,
        "reranker_api_key": rerank_key,
    }


# ---------------------------------------------------------------------------
# System Profile (pure method config; versioned; diffable; daily_routine tag)
# ---------------------------------------------------------------------------

def _system_profiles_dir(root: Path) -> Path:
    return Path(root) / "system-profiles"


def native_document(profile, sut=None):
    method = profile["method"]
    if profile["subject_id"] != "agent_memory":
        return deepcopy(method["system_params"])
    if "native_config" not in profile:
        return native.from_method(method, sut)
    doc = native.validate(profile["native_config"])
    baseline = profile.get("source_method") or native.canvas_method(doc, method.get("access_mode", "sdk"))
    return native.with_canvas_changes(doc, baseline, method, sut)


def _store_profile_file(path, profile, sut=None):
    index = dict(profile)
    document = native.validate(native_document(index, sut), index["subject_id"])
    index["config_fingerprint"] = native_method_fingerprint({**profile, "native_config": document,
                                                            "source_method": profile["method"]})
    method = index.pop("method")
    index.pop("native_config", None)
    index.pop("source_method", None)
    index["native_sha256"] = native.store(path.with_suffix(""), document)
    history = []
    for item in index.get("history", ()):
        item = dict(item)
        if "method" in item:
            old = {"subject_id": index["subject_id"], "method": item.pop("method")}
            item["native_sha256"] = native.store(path.with_suffix(""), native.validate(
                native_document(old, sut), old["subject_id"]))
        history.append(item)
    index["history"] = history
    if index["subject_id"] == "agent_memory":
        index["access_mode"] = method.get("access_mode", "sdk")
    _write_json_atomic(path, index)
    return index


def _load_profile_file(path, sut=None):
    index = _read_json(path)
    if "native_sha256" not in index:
        index = _store_profile_file(path, index, sut)
    doc = native.load(path.with_suffix(""), index["native_sha256"])
    method = (native.canvas_method(doc, index.get("access_mode", "sdk"))
              if index["subject_id"] == "agent_memory" else {"system_params": doc})
    return {**index, "native_config": doc, "method": method, "source_method": deepcopy(method)}


def _normalize_slug(raw: str, fallback: str) -> str:
    cleaned = _SLUG_RE.sub("_", str(raw or "").strip().lower()).strip("_")[:48].strip("_")
    return cleaned or fallback


def _validate_system_method(
    subject_id: str,
    raw_method: Any,
    *,
    extra_specs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_method, Mapping):
        raise ValueError("method 配置必须是对象")
    forbidden_hit = sorted(k for k in raw_method.keys() if k in FORBIDDEN_SYSTEM_METHOD_KEYS)
    if forbidden_hit:
        raise ValueError(
            "记忆方案只保存纯方法配置，禁止包含分支/样本/地址/端口/运行参数: " + ", ".join(forbidden_hit)
        )
    if subject_id == "agent_memory":
        # Phase 65 canonical format support (base_preset + feature_packs + overrides)
        if "base_preset" in raw_method or "feature_packs" in raw_method:
            from . import canonical_method_profile as cmp_mod
            unknown = raw_method.keys() - {"schema_version", "engine", "access_mode", "base_preset", "feature_packs", "overrides"}
            if unknown:
                raise ValueError("method 含未知字段 " + "、".join(sorted(unknown)))
            if raw_method.get("schema_version", cmp_mod.CANONICAL_SCHEMA_VERSION) != cmp_mod.CANONICAL_SCHEMA_VERSION:
                raise ValueError("method.schema_version 版本不受支持")
            return cmp_mod.validate_canonical_method(raw_method, extra_specs=extra_specs)
        engine = validate_engine(raw_method.get("engine", DEFAULT_ENGINE))
        access_mode = str(raw_method.get("access_mode") or "sdk")
        if access_mode not in ("sdk", "mcp"):
            raise ValueError("未知的 Agent Memory 接入方式")
        infer = raw_method.get("infer", False)
        rewrite = raw_method.get("rewrite", False)
        if type(infer) is not bool or type(rewrite) is not bool:
            raise ValueError("infer 与 rewrite 必须是布尔值")
        classifier = str(raw_method.get("classifier") or "keyword")
        if classifier not in ("llm", "keyword"):
            raise ValueError("未知的分类器")
        overrides = validate_overrides(raw_method.get("overrides") or {})
        method: dict[str, Any] = {
            "engine": engine,
            "access_mode": access_mode,
            "infer": infer,
            "classifier": classifier,
            "rewrite": rewrite,
            "overrides": overrides,
        }
        sdk_profile = raw_method.get("sdk_profile")
        if access_mode == "mcp" and sdk_profile is None:
            raise ValueError("MCP 接入需要插件画布/SDK 配置")
        if sdk_profile is not None:
            validated_sdk = sdk.validate(sdk_profile)
            method["sdk_profile"] = validated_sdk
            method["rewrite"] = bool(validated_sdk["query_parser"]["default"]["params"]["rewrite_enabled"])
            if validated_sdk["globals"]["schema_enabled"]:
                method["infer"] = True
        return method

    if subject_id in _COMPETITOR_FIELDS:
        fields = _COMPETITOR_FIELDS[subject_id]
        params = raw_method.get("system_params") if "system_params" in raw_method else raw_method
        if not isinstance(params, Mapping) or set(params) != set(fields):
            raise ValueError("测试对象的原生参数不匹配")
        clean_params: dict[str, Any] = {}
        for key, (label, *bounds) in fields.items():
            val = params[key]
            if bounds:
                if type(val) is not int or not (bounds[0] <= val <= bounds[1]):
                    raise ValueError(f"{label}必须为 {bounds[0]} 至 {bounds[1]} 的整数")
            else:
                if type(val) is not bool:
                    raise ValueError(f"{label}必须是布尔值")
            clean_params[key] = val
        if subject_id == "mnemotree" and clean_params["chunk_overlap"] >= clean_params["chunk_size"]:
            raise ValueError("分块重叠长度必须小于分块大小")
        return {"system_params": clean_params}

    raise ValueError(f"未知的测试对象: {subject_id}")


def compute_system_config_fingerprint(subject_id: str, cutoff: int, cutoffs: list[int], method: Mapping[str, Any]) -> str:
    """Pure method fingerprint; excludes name, description, routine flags, and all deployment fields."""
    if subject_id == "agent_memory":
        if "base_preset" in method or "feature_packs" in method:
            from . import canonical_method_profile as cmp_mod

            method_payload = cmp_mod.method_fingerprint_payload(method)
        elif method.get("sdk_profile"):
            method_payload = {
                "engine": method["engine"],
                "access_mode": method["access_mode"],
                "infer": method["infer"],
                "classifier": method["classifier"],
                "rewrite": method["rewrite"],
                "sdk_method_fields": sdk.method_fields(method["sdk_profile"]),
            }
        else:
            method_payload = {
                "engine": method["engine"],
                "access_mode": method["access_mode"],
                "infer": method["infer"],
                "classifier": method["classifier"],
                "rewrite": method["rewrite"],
                "overrides": active_overrides({**method, "cutoff": cutoff}),
            }
    else:
        method_payload = deepcopy(dict(method))
    return _canonical_sha256({
        "subject_id": subject_id,
        "cutoff": cutoff,
        "cutoffs": sorted(set(cutoffs)),
        "method": method_payload,
    })


def validate_system_profile(
    payload: Mapping[str, Any],
    *,
    profile_id: str | None = None,
    existing: Mapping[str, Any] | None = None,
    extra_specs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("记忆方案必须是对象")
    pid = _validate_slug_id(profile_id or payload.get("id") or f"sp-{uuid4().hex[:10]}", "记忆方案 ID")
    name = _validate_non_empty_name(payload.get("name"), "记忆方案名称", 160)
    description = str(payload.get("description") or "").strip()[:400]
    subject_id = str(payload.get("subject_id") or "agent_memory").strip()
    if subject_id not in ("agent_memory", "resurface", "mnemotree"):
        raise ValueError("未知的测试对象")
    cutoff = _validate_int_range(payload.get("cutoff", 50), "cutoff", 1, 200)
    raw_cutoffs = payload.get("cutoffs")
    if raw_cutoffs is None and isinstance(existing, Mapping) and isinstance(existing.get("cutoffs"), list) and len(existing["cutoffs"]) > 1:
        raw_cutoffs = list(existing["cutoffs"])
    if raw_cutoffs is None:
        cutoffs = [cutoff]
    else:
        if not isinstance(raw_cutoffs, list) or not raw_cutoffs:
            raise ValueError("cutoffs 必须是非空整数列表")
        cutoffs = sorted({_validate_int_range(c, "cutoffs[]", 1, 200) for c in raw_cutoffs})
        if cutoff not in cutoffs:
            cutoffs = sorted({*cutoffs, cutoff})
    raw_method = payload.get("method")
    if raw_method is None:
        raise ValueError("缺少 method 配置")
    method = _validate_system_method(subject_id, raw_method, extra_specs=extra_specs)
    preferred_model = payload.get("preferred_model_profile_id", (existing or {}).get("preferred_model_profile_id", ""))
    if preferred_model:
        preferred_model = _validate_slug_id(preferred_model, "LLM 组件的模型预设 ID")
    daily_routine = payload.get("daily_routine", False)
    if type(daily_routine) is not bool:
        raise ValueError("daily_routine 必须是布尔值")
    routine_group = ""
    routine_tid = ""
    if daily_routine:
        subj_prefix = f"{subject_id}__"
        stripped_pid = pid[len(subj_prefix):] if pid.startswith(subj_prefix) and len(pid) > len(subj_prefix) else pid
        fallback_group = _normalize_slug(stripped_pid, f"routine_{pid[:8]}")
        existing_group = str(existing.get("routine_config_group") or "").strip() if isinstance(existing, Mapping) else ""
        existing_tid = str(existing.get("routine_target_id") or "").strip() if isinstance(existing, Mapping) else ""
        raw_group = str(payload.get("routine_config_group") or existing_group or fallback_group).strip()
        if raw_group.startswith(subj_prefix) and len(raw_group) > len(subj_prefix):
            raw_group = raw_group[len(subj_prefix):]
        routine_group = _normalize_slug(raw_group, fallback_group)
        default_tid = routine_group if routine_group.startswith(subj_prefix) else f"{subj_prefix}{routine_group}"
        raw_tid = str(payload.get("routine_target_id") or existing_tid or default_tid).strip()
        routine_tid = _normalize_slug(raw_tid, default_tid)
    if "routine_order" in payload:
        routine_order = payload.get("routine_order")
    elif isinstance(existing, Mapping):
        routine_order = existing.get("routine_order")
    else:
        routine_order = None
    if routine_order is not None and (type(routine_order) is not int or routine_order < 0):
        raise ValueError("routine_order 必须是非负整数")
    fp = compute_system_config_fingerprint(subject_id, cutoff, cutoffs, method)
    return {
        "schema_version": SYSTEM_PROFILE_SCHEMA_VERSION,
        "id": pid,
        "name": name,
        "description": description,
        "subject_id": subject_id,
        "cutoff": cutoff,
        "cutoffs": cutoffs,
        "method": method,
        "preferred_model_profile_id": preferred_model or "",
        "daily_routine": daily_routine,
        "routine_config_group": routine_group,
        "routine_target_id": routine_tid,
        "routine_order": routine_order,
        "config_fingerprint": fp,
    }


def _profile_from_legacy_task_doc(task_doc: Mapping[str, Any]) -> dict[str, Any]:
    cfg = task_doc.get("config") or {}
    subject = str(cfg.get("subject_id") or "agent_memory")
    cutoff = int(cfg.get("cutoff") or 50)
    if subject == "agent_memory":
        from . import canonical_method_profile as cmp_mod

        legacy_method: dict[str, Any] = {
            "engine": cfg.get("engine", DEFAULT_ENGINE),
            "access_mode": cfg.get("access_mode", "sdk"),
            "infer": bool(cfg.get("infer", False)),
            "classifier": str(cfg.get("classifier") or "keyword"),
            "rewrite": bool(cfg.get("rewrite", False)),
            "overrides": dict(cfg.get("overrides") or {}),
        }
        if cfg.get("sdk_profile"):
            legacy_method["sdk_profile"] = deepcopy(cfg["sdk_profile"])
        method = cmp_mod.migrate_legacy_method_to_canonical(legacy_method)
    else:
        method = {"system_params": dict(cfg.get("system_params") or {})}
    group = str(task_doc.get("routine_config_group") or "")
    tid = str(task_doc.get("routine_target_id") or "")
    pid = _normalize_slug(tid or f"{subject}__{group}" or str(task_doc.get("id") or "")[:12], f"sp_{uuid4().hex[:8]}")
    profile = validate_system_profile(
        {
            "id": pid,
            "name": str(cfg.get("name") or group or pid),
            "description": "自动迁移自既有每日例行配置",
            "subject_id": subject,
            "cutoff": cutoff,
            "cutoffs": [cutoff],
            "method": method,
            "daily_routine": bool(task_doc.get("daily_routine", False)),
            "routine_config_group": group,
            "routine_target_id": tid,
            "routine_order": task_doc.get("routine_order"),
        },
        profile_id=pid,
    )
    if subject == "agent_memory" and cfg.get("sdk_profile"):
        profile.update(native_config=native.from_method(legacy_method), source_method=deepcopy(method))
    return profile


def _seed_system_profiles_unlocked(root: Path, kit: Path | None = None) -> None:
    sdir = _system_profiles_dir(root)
    marker = sdir / ".seeded.json"
    if marker.is_file() or (sdir.is_dir() and any(sdir.glob("*.json"))):
        return
    sdir.mkdir(parents=True, exist_ok=True)
    seeded: list[str] = []
    now = _now_iso()

    # 1. One-shot import from any existing daily_routine legacy task drafts under root
    legacy_routines: list[dict[str, Any]] = []
    for task_file in sorted(Path(root).glob("*/task.json")):
        if not re.fullmatch(r"[0-9a-f]{32}", task_file.parent.name):
            continue
        try:
            tdoc = _read_json(task_file)
        except (OSError, ValueError):
            continue
        if isinstance(tdoc, dict) and tdoc.get("daily_routine") and tdoc.get("status") == "draft":
            legacy_routines.append(tdoc)

    if legacy_routines:
        legacy_routines.sort(key=lambda t: (t.get("routine_order") if isinstance(t.get("routine_order"), int) else 999, t.get("id", "")))
        for tdoc in legacy_routines:
            try:
                prof = _profile_from_legacy_task_doc(tdoc)
            except ValueError:
                continue
            prof.update(revision=1, created=tdoc.get("created") or now, updated=now, created_by=tdoc.get("created_by") or "system-seed", history=[])
            _store_profile_file(sdir / f"{prof['id']}.json", prof)
            seeded.append(prof["id"])
    else:
        # 2. Fall back to daily_suite.yml enabled targets
        suite_path = (Path(kit) / "local-mini8/daily_suite.yml") if kit else _SUITE_PATH
        if suite_path.is_file():
            suite = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
            for idx, target in enumerate(suite.get("targets") or ()):
                if not isinstance(target, dict) or not target.get("enabled", True):
                    continue
                subject = str(target.get("subject_id") or "")
                if subject not in ("agent_memory", "resurface", "mnemotree"):
                    continue
                sp = dict(target.get("system_params") or {})
                cutoff = int(target.get("primary_cutoff") or 50)
                cutoffs = [int(c) for c in (target.get("cutoffs") or [cutoff])]
                if subject == "agent_memory":
                    from . import canonical_method_profile as cmp_mod

                    method = cmp_mod.migrate_legacy_method_to_canonical({
                        "engine": DEFAULT_ENGINE,
                        "access_mode": "sdk",
                        "infer": bool(sp.get("infer", True)),
                        "classifier": str(sp.get("classifier") or ("llm" if sp.get("infer", True) else "keyword")),
                        "rewrite": bool(sp.get("query_rewrite_enabled", False)),
                        "overrides": {},
                    })
                else:
                    method = {"system_params": {k: sp[k] for k in _COMPETITOR_FIELDS[subject] if k in sp}}
                pid = _normalize_slug(str(target.get("id") or f"{subject}__{target.get('config_group')}"), f"sp_{idx}")
                prof = validate_system_profile(
                    {
                        "id": pid,
                        "name": f"{target.get('subject_name') or subject} · {target.get('config_group')}",
                        "description": str(target.get("description") or ""),
                        "subject_id": subject,
                        "cutoff": cutoff,
                        "cutoffs": cutoffs,
                        "method": method,
                        "daily_routine": True,
                        "routine_config_group": str(target.get("config_group") or pid),
                        "routine_target_id": str(target.get("id") or pid),
                        "routine_order": idx,
                    },
                    profile_id=pid,
                )
                prof.update(revision=1, created=now, updated=now, created_by="system-seed", history=[])
                _store_profile_file(sdir / f"{prof['id']}.json", prof)
                seeded.append(prof["id"])

    _write_json_atomic(marker, {"seeded_at": now, "profile_ids": seeded})


def list_system_profiles(root: Path, *, kit: Path | None = None, subject_id: str | None = None,
                         routine_only: bool = False, sut: Path | None = None) -> list[dict[str, Any]]:
    root = Path(root)
    with _file_lock(root / ".system-profiles.lock"):
        _seed_system_profiles_unlocked(root, kit)
        sdir = _system_profiles_dir(root)
        rows: list[dict[str, Any]] = []
        for fpath in sorted(sdir.glob("*.json")):
            if fpath.name.startswith("."):
                continue
            try:
                doc = _load_profile_file(fpath, sut)
            except (OSError, ValueError) as error:
                raise ValueError(f"无法读取方案 {fpath.stem}：{error}") from error
            if not isinstance(doc, dict) or not doc.get("id"):
                continue
            if subject_id and doc.get("subject_id") != subject_id:
                continue
            if routine_only and not doc.get("daily_routine"):
                continue
            rows.append(doc)
    rows.sort(
        key=lambda item: (
            not bool(item.get("daily_routine")),
            item.get("routine_order") if isinstance(item.get("routine_order"), int) else 9999,
            str(item.get("updated") or ""),
        )
    )
    return rows


def get_system_profile(root: Path, profile_id: str, *, kit: Path | None = None) -> dict[str, Any]:
    pid = _validate_slug_id(profile_id, "记忆方案 ID")
    root = Path(root)
    with _file_lock(root / ".system-profiles.lock"):
        _seed_system_profiles_unlocked(root, kit)
        fpath = _system_profiles_dir(root) / f"{pid}.json"
        if not fpath.is_file():
            raise FileNotFoundError(f"记忆方案不存在: {pid}")
        return _load_profile_file(fpath)


def save_system_profile(
    root: Path,
    payload: Mapping[str, Any],
    *,
    profile_id: str | None = None,
    kit: Path | None = None,
    created_by: str = "",
    extra_specs: Mapping[str, Any] | None = None,
    sut: Path | None = None,
) -> dict[str, Any]:
    root = Path(root)
    if not isinstance(payload, Mapping):
        raise ValueError("记忆方案必须是对象")
    target_pid = _validate_slug_id(profile_id or payload.get("id") or f"sp-{uuid4().hex[:10]}", "记忆方案 ID")
    with _file_lock(root / ".system-profiles.lock"):
        _seed_system_profiles_unlocked(root, kit)
        sdir = _system_profiles_dir(root)
        fpath = sdir / f"{target_pid}.json"
        existing = _load_profile_file(fpath) if fpath.is_file() else None
        if "expected_updated" in payload and (existing is None or existing.get("updated") != payload["expected_updated"]):
            raise ValueError("该方案已在其他页面修改或删除。请打开最新方案核对后再保存。")
        validated = validate_system_profile(
            payload,
            profile_id=target_pid,
            existing=existing,
            extra_specs=extra_specs,
        )
        source = {**payload, **validated}
        document = native.validate(native_document(source, sut), validated["subject_id"])
        validated.update(native_config=document, source_method=deepcopy(validated["method"]))
        check_profile_configuration(root, validated, kit=kit, sut=sut, extra_specs=extra_specs, validate_only=True)
        validated["config_fingerprint"] = native_method_fingerprint(validated)
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        if existing is not None:
            history = list(existing.get("history") or [])
            prev_fp = existing.get("config_fingerprint")
            prev_rev = int(existing.get("revision") or 1)
            if prev_fp != validated["config_fingerprint"] or existing.get("native_config") != document:
                history.append({
                    "revision": prev_rev,
                    "config_fingerprint": prev_fp,
                    "updated": existing.get("updated"),
                    "cutoff": existing.get("cutoff"),
                    "native_sha256": existing["native_sha256"],
                })
                history = history[-MAX_PROFILE_HISTORY:]
                revision = prev_rev + 1
            else:
                revision = prev_rev
            validated.update(
                revision=revision,
                created=existing.get("created") or now,
                updated=now,
                created_by=existing.get("created_by") or created_by,
                history=history,
            )
        else:
            validated.update(
                revision=1,
                created=now,
                updated=now,
                created_by=created_by,
                history=[],
            )
        validated["native_sha256"] = _store_profile_file(fpath, validated)["native_sha256"]
    return deepcopy(validated)


def delete_system_profile(root: Path, profile_id: str, *, kit: Path | None = None) -> dict[str, Any]:
    pid = _validate_slug_id(profile_id, "记忆方案 ID")
    root = Path(root)
    with _file_lock(root / ".system-profiles.lock"):
        _seed_system_profiles_unlocked(root, kit)
        fpath = _system_profiles_dir(root) / f"{pid}.json"
        if not fpath.is_file():
            raise FileNotFoundError(f"记忆方案不存在: {pid}")
        fpath.unlink()
    return {"deleted": True, "id": pid}


# ---------------------------------------------------------------------------
# Structured Config Diff (used by Config Library UI & daily_diff.py)
# ---------------------------------------------------------------------------

def _flatten_for_diff(obj: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(obj, Mapping):
        if not obj:
            return {prefix: {}} if prefix else {}
        out: dict[str, Any] = {}
        for k in sorted(obj.keys(), key=str):
            key_path = f"{prefix}.{k}" if prefix else str(k)
            out.update(_flatten_for_diff(obj[k], key_path))
        return out
    return {prefix: obj}


def diff_profile_dicts(
    base_map: Mapping[str, Any],
    head_map: Mapping[str, Any],
    *,
    base_label: str = "base",
    head_label: str = "head",
    base_fingerprint: str = "",
    head_fingerprint: str = "",
) -> dict[str, Any]:
    flat_a = _flatten_for_diff(base_map)
    flat_b = _flatten_for_diff(head_map)
    all_keys = sorted(set(flat_a.keys()) | set(flat_b.keys()))
    changes: list[dict[str, Any]] = []
    for key in all_keys:
        in_a = key in flat_a
        in_b = key in flat_b
        val_a = flat_a.get(key)
        val_b = flat_b.get(key)
        if in_a and not in_b:
            changes.append({"path": key, "kind": "removed", "base": val_a, "head": None})
        elif not in_a and in_b:
            changes.append({"path": key, "kind": "added", "base": None, "head": val_b})
        elif val_a != val_b:
            changes.append({"path": key, "kind": "changed", "base": val_a, "head": val_b})
    return {
        "same": len(changes) == 0,
        "base_label": base_label,
        "head_label": head_label,
        "base_fingerprint": base_fingerprint,
        "head_fingerprint": head_fingerprint,
        "change_count": len(changes),
        "changes": changes,
    }


def _semantic_snapshot_for_diff(profile: Mapping[str, Any]) -> dict[str, Any]:
    subject = str(profile.get("subject_id") or "agent_memory")
    return {
        "subject_id": subject,
        "cutoff": profile.get("cutoff"),
        "cutoffs": profile.get("cutoffs"),
        "access_mode": profile["method"].get("access_mode"),
        "native": native_document(profile),
    }


def native_method_fingerprint(profile):
    default_mode = "sdk" if profile["subject_id"] == "agent_memory" else None
    return _canonical_sha256([profile["subject_id"], profile.get("cutoffs") or [profile["cutoff"]], profile["cutoff"],
                              profile["method"].get("access_mode", default_mode), native.method_digest(native_document(profile))])


def system_profile_yaml(profile):
    return native.dump(native_document(profile))


def parse_system_profile_yaml(text, *, subject="agent_memory", access_mode="sdk"):
    from .canonical_method_profile import parse_config_yaml

    document = native.validate(parse_config_yaml(text), subject)
    method = (native.canvas_method(document, access_mode) if subject == "agent_memory"
              else _validate_system_method(subject, {"system_params": document}))
    return {"subject_id": subject, "method": method, "source_method": deepcopy(method), "native_config": document}


def _check_model_choices(method, model):
    overrides = method.get("overrides", {})
    roles = model["roles"]
    if "llm.default.target" in overrides:
        raise ValueError("llm.default.target 由评测适配器 evaluation_llm 接管，请在 LLM 组件选择模型预设")
    effort = "llm.default.params.reasoning_effort"
    if effort in overrides and overrides[effort] != roles["construction_llm"].get("reasoning_effort", ""):
        raise ValueError(f"{effort} 与模型预设的推理强度不一致")
    for name in ("default", "schema_entities"):
        key = f"vector_store.{name}.params.dim"
        if key in overrides and overrides[key] != roles["embedding"]["dimensions"]:
            raise ValueError(f"{key} 与模型预设的 Embedding 维度 {roles['embedding']['dimensions']} 不一致")
    rank = roles.get("reranker") or {}
    key = "reranker.default.params.reranker_dialect"
    if key in overrides and rank.get("enabled") and overrides[key] != rank["dialect"]:
        raise ValueError(f"{key} 与模型预设的精排协议 {rank['dialect']} 不一致")


def check_profile_configuration(root, profile, *, kit=None, sut=None, extra_specs=None, validate_only=False):
    from . import canonical_method_profile as canonical

    preferred = profile.get("preferred_model_profile_id")
    if not preferred:
        raise ValueError("LLM · 请选择模型预设（preferred_model_profile_id）")
    model = get_model_profile(root, preferred, kit)
    method = profile["method"]
    if profile["subject_id"] != "agent_memory" or "base_preset" not in method:
        return
    _check_model_choices(method, model)
    canonical.check_canvas_configuration(method, extra_specs=extra_specs, sut=sut)
    if "native_config" in profile:
        sdk.canvas_features.validate_pipeline_references(profile["native_config"], method["overrides"])
        if validate_only or sut is None:
            return {"memory_api": profile["native_config"]}
    if sut is not None:
        base = yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/longmemeval_0804.yml").read_text())["memory_api"]
        options = compile_profile_to_console_config(profile, model, sample=None)
        try:
            if "sdk_profile" in options:
                snapshot = sdk.validate(options["sdk_profile"])
                roles = model["roles"]
                _, _, bindings = sdk.bind(snapshot, options, os.environ)
                compiled = sdk.assemble_settings(base, snapshot, bindings, roles["construction_llm"],
                                                 roles["embedding"]["model"], options, sut)
            else:
                compiled = canonical.compile_canonical_to_memory_api(base, method, sut=sut,
                    embedding_dimensions=model["roles"]["embedding"]["dimensions"])
            if "native_config" in profile:
                compiled["memory_api"] = native.bind_for_evaluation(profile["native_config"], compiled["memory_api"], sut)
            sdk.canvas_features.validate_pipeline_references(compiled["memory_api"], method["overrides"])
            return {"memory_api": compiled["memory_api"]}
        except FileNotFoundError as error:
            raise ValueError(f"被测源码缺少装配文件 {Path(error.filename).name}") from error


def diff_system_profiles(root: Path, id_a: str, id_b: str, *, kit: Path | None = None) -> dict[str, Any]:
    prof_a = get_system_profile(root, id_a, kit=kit)
    prof_b = get_system_profile(root, id_b, kit=kit)
    result = diff_profile_dicts(
        _semantic_snapshot_for_diff(prof_a),
        _semantic_snapshot_for_diff(prof_b),
        base_label=f"{prof_a['name']} (v{prof_a.get('revision', 1)})",
        head_label=f"{prof_b['name']} (v{prof_b.get('revision', 1)})",
        base_fingerprint=str(prof_a.get("config_fingerprint") or ""),
        head_fingerprint=str(prof_b.get("config_fingerprint") or ""),
    )
    result["base_id"] = prof_a["id"]
    result["head_id"] = prof_b["id"]

    def yaml_lines(profile: Mapping[str, Any]) -> list[str]:
        return system_profile_yaml(profile).splitlines()

    left, right = yaml_lines(prof_a), yaml_lines(prof_b)
    rows = []
    for tag, a, b, c, d in SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
        for offset in range(max(b - a, d - c)):
            i, j = a + offset, c + offset
            rows.append({"kind": "insert" if i >= b else "delete" if j >= d else tag,
                         "left": [i + 1, left[i]] if i < b else None,
                         "right": [j + 1, right[j]] if j < d else None})
    result["yaml_rows"] = rows
    return result


# ---------------------------------------------------------------------------
# 4-Dimension Compilation: (SystemProfile + ModelProfile + EvalSet + Runtime)
# ---------------------------------------------------------------------------

def compile_profile_to_console_config(
    system_profile: Mapping[str, Any],
    model_profile: Mapping[str, Any],
    *,
    sample: Any,
    sut_source_cfg: Mapping[str, Any] | None = None,
    runtime: Mapping[str, Any] | None = None,
    bench: Path | None = None,
    name_override: str = "",
    allow_local: bool = False,
    task_root: Path | None = None,
) -> dict[str, Any]:
    """Assemble a legacy-compatible console task config dict from the 4 orthogonal dimensions."""
    rt = dict(runtime or {})
    subject = str(system_profile["subject_id"])
    roles = model_profile["roles"]
    main_llm = roles["construction_llm"]
    method = deepcopy(dict(system_profile["method"]))
    if rt.get("cache"):
        cache = rt["cache"]
    elif task_root is not None:
        from . import daily_console as dc_mod

        cache = dc_mod.cache_defaults(task_root)
    else:
        cache = environments.profiles()["cache_defaults"]
    cache_scope = str(rt.get("cache_scope") or "shared_ro")
    env_cfg = rt.get("environment") or environments.default_environment(subject, bench)
    task_name = name_override.strip() or str(system_profile["name"])

    base_cfg: dict[str, Any] = {
        "subject_id": subject,
        "name": task_name,
        "sample": sample,
        "endpoint": main_llm["base_url"],
        "model": main_llm["model"],
        "max_tokens": int(main_llm["max_tokens"]),
        "cutoff": int(system_profile["cutoff"]),
        "cache": dict(cache),
        "cache_scope": cache_scope,
        "environment": dict(env_cfg),
    }

    if subject == "agent_memory":
        if "base_preset" in method or "feature_packs" in method:
            from . import canonical_method_profile as cmp_mod

            _check_model_choices(method, model_profile)
            legacy_fields = cmp_mod.to_console_fields(method)
        else:
            legacy_fields = method
        from . import daily_console as dc_mod

        document = native_document(system_profile)
        base_cfg.update({
            "engine": legacy_fields.get("engine", DEFAULT_ENGINE),
            "access_mode": legacy_fields.get("access_mode", "sdk"),
            "backend_mode": str(rt.get("backend_mode") or "ephemeral-docker"),
            "sut_source": sut_source.normalize_sut_source(sut_source_cfg, allow_local=allow_local),
            "workers": int(rt.get("workers") or dc_mod.default_workers()),
            "infer": bool(legacy_fields.get("infer", False)),
            "classifier": str(legacy_fields.get("classifier") or "keyword"),
            "rewrite": bool(legacy_fields.get("rewrite", False)),
            "redis_port": int(rt.get("redis_port") or 16483),
            "es_port": int(rt.get("es_port") or 19200),
            "milvus_port": int(rt.get("milvus_port") or 19539),
            "overrides": dict(legacy_fields.get("overrides") or {}),
        })
        if legacy_fields.get("canonical_profile"):
            base_cfg["canonical_profile"] = deepcopy(legacy_fields["canonical_profile"])
        if legacy_fields.get("sdk_profile"):
            sdk_doc = deepcopy(legacy_fields["sdk_profile"])
            # Bind ModelProfile roles cleanly into SDK profile slots
            g = sdk_doc["globals"]
            g["llm_model"] = main_llm["model"]
            g["llm_base_url"] = main_llm["base_url"]
            g["llm_max_tokens"] = int(main_llm["max_tokens"])
            g["llm_temperature"] = float(main_llm["temperature"])
            g["embedder_model"] = roles["embedding"]["model"]
            g["embedder_base_url"] = roles["embedding"]["base_url"]
            g["embedder_dim"] = int(roles["embedding"]["dimensions"])
            sdk_doc["vector_store"]["default"]["params"]["dim"] = int(roles["embedding"]["dimensions"])
            if "schema_entities" in sdk_doc.get("vector_store", {}):
                sdk_doc["vector_store"]["schema_entities"]["params"]["dim"] = int(roles["embedding"]["dimensions"])
            reranker_role = roles.get("reranker") or {}
            instance = document.get("reranker", {}).get("default", {})
            params = instance.get("params", {}) if isinstance(instance, dict) else {}
            for key in ("reranker_model", "reranker_base_url", "reranker_ssl_verify", "reranker_dialect"):
                value = params.get(key, document.get("globals", {}).get(key))
                if value is not None and "${" not in str(value):
                    g[key] = sdk_doc["reranker"]["default"]["params"][key] = value
            if reranker_role.get("enabled") and reranker_role.get("model") and reranker_role.get("base_url"):
                g["reranker_model"] = reranker_role["model"]
                g["reranker_base_url"] = reranker_role["base_url"]
                g["reranker_dialect"] = reranker_role.get("dialect", "cohere")
                rparams = sdk_doc["reranker"]["default"]["params"]
                rparams["reranker_model"] = reranker_role["model"]
                rparams["reranker_base_url"] = reranker_role["base_url"]
                rparams["reranker_dialect"] = reranker_role.get("dialect", "cohere")
            base_cfg["sdk_profile"] = sdk_doc
        base_cfg["native_config"] = document
    else:
        base_cfg["system_params"] = dict(method["system_params"])

    return base_cfg


def profile_metadata_for_target(
    system_profile: Mapping[str, Any],
    model_profile: Mapping[str, Any],
) -> dict[str, Any]:
    """Return structured provenance & fingerprint metadata attached to suite targets and reports."""
    roles = model_profile["roles"]
    return {
        "system_profile_id": system_profile["id"],
        "system_profile_name": system_profile["name"],
        "system_profile_revision": int(system_profile.get("revision") or 1),
        "config_fingerprint": str(system_profile["config_fingerprint"]),
        "model_profile_id": model_profile["id"],
        "model_profile_name": model_profile["name"],
        "profile_details": {
            "description": system_profile.get("description", ""),
            "daily_routine": bool(system_profile.get("daily_routine")),
            "access_mode": system_profile.get("method", {}).get("access_mode"),
            "roles": {name: {key: role[key] for key in
                             ("model", "enabled", "dimensions", "reasoning_effort", "dialect") if key in role}
                      for name, role in roles.items() if role},
        },
        "sut_model_fingerprint": str(model_profile["sut_model_fingerprint"]),
        "judge_model_fingerprint": str(model_profile["judge_model_fingerprint"]),
        "judge_model": str(roles["judge_llm"]["model"]),
        "judge_base_url": str(roles["judge_llm"]["base_url"]),
        "qa_model": str(roles["qa_llm"]["model"]),
        "embedding_model": str(roles["embedding"]["model"]),
        "reranker_model": str(roles["reranker"]["model"]) if roles.get("reranker", {}).get("enabled") else "",
    }


def preview_1d_sweep(
    system_profile: Mapping[str, Any],
    param_key: str,
    values: list[Any],
    *,
    max_variants: int = 8,
) -> list[dict[str, Any]]:
    """Expand a 1D safe scalar/enum parameter sweep into concrete, fully validated SystemProfiles."""
    key = str(param_key or "").strip()
    if not key:
        raise ValueError("请指定要扫描的参数键名（param_key）")
    if not isinstance(values, list) or len(values) < 2:
        raise ValueError("参数扫描至少需要 2 个候选值")
    if len(values) > max_variants:
        raise ValueError(f"单次 1D 变体扫描最多支持 {max_variants} 个候选值")
    if key in FORBIDDEN_SYSTEM_METHOD_KEYS:
        raise ValueError(f"禁止扫描非方法参数: {key}")

    subject = str(system_profile["subject_id"])
    variants: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    for idx, val in enumerate(values):
        clone = deepcopy(dict(system_profile))
        val_slug = _normalize_slug(str(val), f"v{idx}")
        clone["id"] = _normalize_slug(f"{system_profile['id']}__{key.split('.')[-1]}_{val_slug}", f"sw_{idx}")
        clone["name"] = f"{system_profile['name']} [{key.split('.')[-1]}={val}]"
        clone["daily_routine"] = False
        clone["routine_config_group"] = ""
        clone["routine_target_id"] = ""

        if key == "cutoff":
            clone["cutoff"] = val
            clone["cutoffs"] = [val]
        elif subject == "agent_memory":
            method = deepcopy(dict(clone["method"]))
            if key in ("engine", "access_mode"):
                method[key] = val
            elif "base_preset" in method or "feature_packs" in method:
                ov = dict(method.get("overrides") or {})
                ov[key] = val
                method["overrides"] = ov
            elif key in ("infer", "classifier", "rewrite"):
                method[key] = val
            else:
                ov = dict(method.get("overrides") or {})
                ov[key] = val
                method["overrides"] = ov
            clone["method"] = method
        else:
            sp = dict((clone["method"] or {}).get("system_params") or {})
            if key not in sp:
                raise ValueError(f"竞品 {subject} 不支持扫描参数: {key}")
            sp[key] = val
            clone["method"] = {"system_params": sp}

        validated = validate_system_profile(clone, profile_id=clone["id"])
        validated.update(native_config=native_document(clone), source_method=deepcopy(validated["method"]))
        validated["config_fingerprint"] = native_method_fingerprint(validated)
        validated["revision"] = int(system_profile.get("revision") or 1)
        duplicate = validated["config_fingerprint"] in seen_fps
        seen_fps.add(validated["config_fingerprint"])
        variants.append({
            "index": idx,
            "param_key": key,
            "value": val,
            "label": validated["name"],
            "config_fingerprint": validated["config_fingerprint"],
            "duplicate": duplicate,
            "profile": validated,
        })
    return variants
