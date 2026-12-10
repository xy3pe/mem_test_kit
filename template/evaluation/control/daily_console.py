"""Local daily task lifecycle. The existing daily runner owns all evaluation work."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from .memory_overrides import (DEFAULT_ENGINE, ENGINES, FEATURES, PARAMETERS, REFERENCE_REVISION, TREE,
                               active_overrides, validate_engine, validate_overrides)
from .console_sampling import catalog, sample_count, sampling_contract, validate_sample
from . import console_environment as environments
from . import console_profiles as profiles
from . import native_profiles as native_profiles
from . import console_sdk_profile as sdk
from . import sut_source
from ..storage.evaluation_jobs import EvaluationJobStore
from ..storage.run_store import RunStore


HISTORICAL_CACHE = {"llm": True, "embedding": True}
CACHE_SCOPES = ("isolated", "shared_ro", "shared")
BACKEND_MODES = ("external", "ephemeral-docker")
DEFAULT = {
    "subject_id": "agent_memory",
    "engine": DEFAULT_ENGINE,
    "access_mode": "sdk",
    "environment": environments.default_environment("agent_memory"),
    "cache": environments.profiles()["cache_defaults"],
    "cache_scope": "shared_ro",
    "backend_mode": "external",
    "sut_source": dict(sut_source.EMPTY_SUT_SOURCE),
    "name": "Agent Memory 单题验证", "sample": "one",
    "endpoint": "https://113.46.219.251/v1", "model": "DeepSeek-V4.1-Flash-1017",
    "max_tokens": 4096, "workers": 1, "cutoff": 10, "infer": False,
    "classifier": "keyword", "rewrite": False, "redis_port": 16483,
    "es_port": 19200, "milvus_port": 19539, "overrides": {},
}
ID = re.compile(r"[0-9a-f]{32}")
SUITE = Path(__file__).resolve().parents[3] / "local-mini8/daily_suite.yml"
COMMON = ("endpoint", "model", "max_tokens", "sample", "cache", "cache_scope")
COMPETITOR_FIELDS = {
    "resurface": {
        "batch_size": ("写入批大小", 1, 256),
        "embed_max_concurrency": ("向量请求并发数", 1, 256),
        "rerank_enabled": ("启用重排",), "stem_english": ("英语词干提取",),
        "neighbour_candidates": ("召回相邻片段",),
    },
    "mnemotree": {
        "batch_size": ("写入批大小", 1, 256), "chunk_size": ("分块大小", 1, 65536),
        "chunk_overlap": ("分块重叠长度", 0, 65535),
    },
}


@lru_cache(maxsize=1)
def subject_catalog():
    targets = yaml.safe_load(SUITE.read_text())["targets"]
    subjects = {"agent_memory": {"label": "Agent Memory", "config": DEFAULT}}
    for subject, fields in COMPETITOR_FIELDS.items():
        target = next(t for t in targets if t["subject_id"] == subject and t["enabled"])
        label = target["subject_name"]
        subjects[subject] = {
            "label": label, "fields": fields, "checkout": target["system_params"]["adapter"],
            "config": {**{k: DEFAULT[k] for k in COMMON}, "subject_id": subject,
                       "environment": environments.default_environment(subject),
                       "name": f"{label} 单题验证", "cutoff": target["primary_cutoff"],
                       "system_params": {k: target["system_params"][k] for k in fields}},
        }
    return subjects


class Conflict(ValueError):
    """The task has started or is being edited."""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


DEFAULT_WORKERS = 32


def default_workers(fallback: int = DEFAULT_WORKERS) -> int:
    raw = os.getenv("MINI8_WORKERS", "").strip()
    if raw:
        try:
            return max(1, min(40, int(raw)))
        except ValueError:
            pass
    return max(1, min(40, int(fallback)))


def defaults(bench=None, *, cache=None):
    subjects = deepcopy(subject_catalog())
    if cache is not None:
        for spec in subjects.values():
            spec["config"]["cache"] = dict(cache)
    deployment = {}
    if bench is not None:
        deployment["environments"] = environments.inventory(bench)
        for subject, spec in subjects.items():
            spec["config"]["environment"] = environments.default_environment(subject, bench)
            if subject in COMPETITOR_FIELDS:
                spec["revision"] = environments.checkout_revision(bench / "env" / spec["checkout"])
    return {
        **deployment, "config": subjects["agent_memory"]["config"], "default_workers": default_workers(),
        "samples": catalog(), "subjects": subjects,
        "memory_engines": ENGINES, "memory_tree": TREE, "memory_features": FEATURES, "catalog_revision": REFERENCE_REVISION,
        "parameters": {k: {"integer": f["type"] == "integer", "min": f["min"], "max": f["max"]}
                       for k, f in PARAMETERS.items() if f["type"] in ("integer", "number")},
    }


def validate_cache(value):
    if (not isinstance(value, dict) or value.keys() != environments.CACHE_DATABASES.keys()
            or not all(type(v) is bool for v in value.values())):
        raise ValueError("LLM 和 Embedding 缓存开关必须分别为布尔值")
    return dict(value)


def validate_cache_scope(value):
    if not isinstance(value, str) or value not in CACHE_SCOPES:
        raise ValueError("缓存目录策略必须为 isolated、shared_ro 或 shared")
    return value


def validate_backend_mode(value):
    if not isinstance(value, str) or value not in BACKEND_MODES:
        raise ValueError("后端模式必须为 external 或 ephemeral-docker")
    return value


def config_from_json(
    payload,
    bench=None,
    *,
    default_cache=None,
    default_engine=DEFAULT_ENGINE,
    allow_local_sut=False,
):
    if not isinstance(payload, dict):
        raise ValueError("任务配置必须是对象")
    cfg = {"subject_id": "agent_memory", **payload}
    native_document = cfg.pop("native_config", None)
    subject = cfg["subject_id"]
    if not isinstance(subject, str) or subject not in subject_catalog():
        raise ValueError("未知的测试对象")
    if subject == "agent_memory":
        sdk_profile = cfg.pop("sdk_profile", None)
        canonical_profile_doc = cfg.pop("canonical_profile", None)
        cfg.setdefault("access_mode", "sdk")
        if cfg["access_mode"] not in ("sdk", "mcp"):
            raise ValueError("未知的 Agent Memory 接入方式")
        if cfg["access_mode"] == "mcp" and sdk_profile is None:
            raise ValueError("MCP 服务需要插件画布配置")
        cfg["engine"] = validate_engine(cfg.get("engine", default_engine))
        cfg["backend_mode"] = validate_backend_mode(cfg.get("backend_mode", "external"))
        cfg["sut_source"] = sut_source.normalize_sut_source(
            cfg.get("sut_source"), allow_local=allow_local_sut
        )
    cfg["environment"] = environments.validate_environment(
        cfg.get("environment", environments.default_environment(subject, bench)), subject)
    cfg["cache"] = validate_cache(cfg.get("cache", HISTORICAL_CACHE if default_cache is None else default_cache))
    cfg["cache_scope"] = validate_cache_scope(cfg.get("cache_scope", "isolated"))
    if set(cfg) != set(subject_catalog()[subject]["config"]):
        raise ValueError("任务配置字段不完整或包含未知字段")
    for field in ("name", "model", "endpoint"):
        val = cfg[field]
        if not isinstance(val, str) or not val.strip() or len(val) > 240 or any(ord(c) < 32 for c in val) or "$" in val:
            raise ValueError(f"无效的 {field}")
        cfg[field] = val.strip()
    url = urlsplit(cfg["endpoint"])
    if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment:
        raise ValueError("模型地址应为不含凭据和查询参数的 HTTP(S) API 地址")
    cfg["endpoint"] = cfg["endpoint"].rstrip("/")
    cfg["sample"] = validate_sample(cfg["sample"])
    for key, upper in {"max_tokens": 131072, "cutoff": 200}.items():
        if type(cfg[key]) is not int or not 1 <= cfg[key] <= upper:
            raise ValueError(f"{key} 必须是 1 至 {upper} 的整数")
    if subject in COMPETITOR_FIELDS:
        params, fields = cfg["system_params"], COMPETITOR_FIELDS[subject]
        if not isinstance(params, dict) or set(params) != set(fields):
            raise ValueError("测试对象的原生参数不匹配")
        for key, (label, *bounds) in fields.items():
            val = params[key]
            if bounds and (type(val) is not int or not bounds[0] <= val <= bounds[1]):
                raise ValueError(f"{label}必须为 {bounds[0]} 至 {bounds[1]} 的整数")
            if not bounds and type(val) is not bool:
                raise ValueError(f"{label}必须是布尔值")
        if subject == "mnemotree" and params["chunk_overlap"] >= params["chunk_size"]:
            raise ValueError("分块重叠长度必须小于分块大小")
        return cfg
    if cfg["classifier"] not in ("llm", "keyword"):
        raise ValueError("未知的分类器")
    for key in ("infer", "rewrite"):
        if type(cfg[key]) is not bool:
            raise ValueError(f"{key} 必须是布尔值")
    for key, upper in {"workers": 40,
                       "redis_port": 65535, "es_port": 65535, "milvus_port": 65535}.items():
        if type(cfg[key]) is not int or not 1 <= cfg[key] <= upper:
            raise ValueError(f"{key} 必须是 1 至 {upper} 的整数")
    cfg["overrides"] = validate_overrides(cfg["overrides"])
    if sdk_profile is not None:
        cfg["sdk_profile"] = sdk.validate(sdk_profile)
        cfg["rewrite"] = sdk_profile["query_parser"]["default"]["params"]["rewrite_enabled"]
        if sdk_profile["globals"]["schema_enabled"]:
            cfg["infer"] = True
    if canonical_profile_doc is not None:
        from . import canonical_method_profile as cmp_mod

        cfg["canonical_profile"] = cmp_mod.validate_canonical_method(canonical_profile_doc)
    if native_document is not None:
        cfg["native_config"] = native_profiles.validate(native_document, subject)
    return cfg


def validate_memory_config(payload):
    fields = ("engine", "classifier", "cutoff", "infer", "rewrite", "overrides")
    if set(payload) != set(fields):
        raise ValueError("Agent Memory 配置需要且仅接受 " + ", ".join(fields))
    cfg = config_from_json({**DEFAULT, **payload})
    return {k: cfg[k] for k in fields}


def write_json(path, obj):
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf8"))


def cache_defaults(root):
    try:
        return validate_cache(read_json(root / "cache-defaults.json"))
    except FileNotFoundError:
        return validate_cache(environments.profiles()["cache_defaults"])


def update_cache_default(root, change):
    if not isinstance(change, dict) or len(change) != 1 or not change.keys() <= environments.CACHE_DATABASES.keys():
        raise ValueError("请选择一个缓存开关")
    with (root / ".cache-defaults.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        settings = validate_cache({**cache_defaults(root), **change})
        write_json(root / "cache-defaults.json", settings)
    return settings


def cache_usage(root, bench):
    directories = (p.parent / "cache" for p in root.glob("*/task.json") if ID.fullmatch(p.parent.name))
    return {"shared": environments.cache_storage([bench / "cache"]),
            "tasks": environments.cache_storage(directories)}


def read_task(folder):
    task = read_json(folder / "task.json")
    task.setdefault("created_by", "")
    if not task.get("trigger_source"):
        task["trigger_source"] = (
            "daily_schedule"
            if task["created_by"] in {"daily", "daily-schedule"}
            else ("daily_manual" if task.get("daily_batch_id") else "manual")
        )
    task["config"].setdefault("cache", dict(HISTORICAL_CACHE))
    task["config"].setdefault("cache_scope", "isolated")
    task.setdefault("daily_routine", False)
    if task["config"].get("subject_id", "agent_memory") == "agent_memory":
        task["config"].setdefault("engine", "in_memory")
        task["config"].setdefault("access_mode", "sdk")
        task["config"].setdefault("backend_mode", "external")
        task["config"].setdefault("sut_source", dict(sut_source.EMPTY_SUT_SOURCE))
    return task


_ROUTINE_SLUG_RE = re.compile(r"[^a-z0-9_]+")
ROUTINE_SEED_FILE = ".routine-seeded.json"
ROUTINE_SEED_LOCK = ".routine-seed.lock"


def _normalize_routine_slug(raw: str, fallback: str) -> str:
    cleaned = _ROUTINE_SLUG_RE.sub("_", str(raw or "").strip().lower()).strip("_")
    cleaned = cleaned[:48].strip("_")
    return cleaned or fallback


def _ensure_routine_identity(
    task: dict,
    *,
    target_id: str | None = None,
    config_group: str | None = None,
) -> None:
    if not task.get("daily_routine"):
        return
    subject = str(task.get("config", {}).get("subject_id") or "agent_memory")
    fallback_group = f"routine_{task['id'][:8]}"
    group = _normalize_routine_slug(
        config_group if config_group is not None else task.get("routine_config_group") or "",
        fallback_group,
    )
    tid = _normalize_routine_slug(
        target_id if target_id is not None else task.get("routine_target_id") or f"{subject}__{group}",
        f"{subject}__{group}",
    )
    task["routine_config_group"] = group
    task["routine_target_id"] = tid


def _pop_routine_fields(payload):
    if not isinstance(payload, dict):
        return payload, None, None, None
    data = dict(payload)
    routine = data.pop("daily_routine", None)
    if routine is not None and type(routine) is not bool:
        raise ValueError("daily_routine 必须是布尔值")
    target_id = data.pop("routine_target_id", None)
    config_group = data.pop("routine_config_group", None)
    return data, routine, target_id, config_group


def _parse_local_env_public(kit: Path, bench: Path | None) -> dict[str, str]:
    """Read non-secret default variables from local.env if present."""
    candidates = []
    if bench is not None:
        candidates.append(Path(bench) / "mem_test_kit/local-mini8/local.env")
        candidates.append(Path(bench) / "local-mini8/local.env")
    candidates.append(Path(kit) / "local-mini8/local.env")
    allowed = {
        "MODEL_NAME",
        "API_BASE",
        "MINI8_WORKERS",
        "MINI8_BACKEND_MODE",
        "MINI8_BACKEND_IMAGE",
        "MINI8_SAMPLING_CONFIG",
    }
    env_map: dict[str, str] = {}
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            m = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)=(.+)$", line)
            if not m or m.group(1) not in allowed:
                continue
            key = m.group(1)
            raw_val = m.group(2).strip()
            # Strip inline comments only outside quotes
            if raw_val.startswith('"') and '"' in raw_val[1:]:
                val = raw_val[1:raw_val.index('"', 1)]
            elif raw_val.startswith("'") and "'" in raw_val[1:]:
                val = raw_val[1:raw_val.index("'", 1)]
            else:
                val = raw_val.split("#", 1)[0].strip()
            # Resolve ${VAR:-default}
            sub = re.fullmatch(r"\$\{[A-Z0-9_]+:-([^}]*)\}", val)
            if sub:
                val = sub.group(1)
            if val and "$" not in val:
                env_map[key] = val
        break
    return env_map


def _resolve_suite_value(raw, env_map: dict[str, str], fallback):
    if not isinstance(raw, str):
        return raw if raw is not None else fallback
    m = re.fullmatch(r"\$\{([A-Z0-9_]+):-([^}]*)\}", raw.strip())
    if m:
        var, default = m.group(1), m.group(2)
        return env_map.get(var) or os.getenv(var) or default or fallback
    return raw.strip() or fallback


def task_dir(root, ident):
    if not ID.fullmatch(ident) or not (root / ident / "task.json").is_file():
        raise FileNotFoundError("找不到任务")
    return root / ident


def create(root, payload, bench=None, *, created_by="", allow_local_sut=False):
    clean_payload, daily_routine, routine_tid, routine_group = _pop_routine_fields(payload)
    cfg = config_from_json(
        clean_payload, bench, default_cache=cache_defaults(root), allow_local_sut=allow_local_sut
    )
    ident = uuid4().hex
    folder = root / ident
    folder.mkdir(mode=0o700)
    task = dict(id=ident, config=cfg, status="draft", created=now(), created_by=str(created_by or ""),
                started=None, ended=None, completed=None, planned=sample_count(cfg["sample"]), score=None,
                has_report=False, detail="", daily_routine=bool(daily_routine))
    _ensure_routine_identity(task, target_id=routine_tid, config_group=routine_group)
    write_json(folder / "task.json", task)
    return task


def list_routine_configs(root) -> list[dict]:
    root = Path(root)
    if not root.is_dir():
        return []
    items = []
    for task_file in root.glob("*/task.json"):
        if not ID.fullmatch(task_file.parent.name):
            continue
        try:
            task = read_task(task_file.parent)
        except (OSError, ValueError, KeyError):
            continue
        if task.get("status") == "draft" and task.get("daily_routine"):
            _ensure_routine_identity(task)
            items.append(task)
    items.sort(key=lambda t: (int(t.get("routine_order", 1000)), str(t.get("created") or ""), t["id"]))
    return items


def ensure_default_routine_configs(root, bench=None, kit=None, *, allow_local_sut=False) -> list[dict]:
    """Seed one editable console config per enabled target in daily_suite.yml (once per task_root)."""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    kit_path = Path(kit).resolve() if kit is not None else SUITE.parents[1]
    lock_path = root / ROUTINE_SEED_LOCK
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = list_routine_configs(root)
        seed_marker = root / ROUTINE_SEED_FILE
        if existing or seed_marker.is_file():
            return existing
        suite_path = kit_path / "local-mini8/daily_suite.yml"
        if not suite_path.is_file():
            suite_path = SUITE
        suite = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
        defaults_cfg = suite.get("defaults") or {}
        llm_defaults = defaults_cfg.get("llm") or {}
        env_map = _parse_local_env_public(kit_path, bench)

        endpoint = str(_resolve_suite_value(llm_defaults.get("endpoint"), env_map, DEFAULT["endpoint"]))
        model = str(_resolve_suite_value(llm_defaults.get("model"), env_map, DEFAULT["model"]))
        try:
            max_tokens = int(_resolve_suite_value(llm_defaults.get("max_tokens"), env_map, 65536))
        except (TypeError, ValueError):
            max_tokens = 65536
        try:
            workers = max(1, min(40, int(_resolve_suite_value(defaults_cfg.get("workers"), env_map, 32))))
        except (TypeError, ValueError):
            workers = 32
        backend_mode = env_map.get("MINI8_BACKEND_MODE", "ephemeral-docker")
        if backend_mode not in BACKEND_MODES:
            backend_mode = "ephemeral-docker"
        sampling_raw = env_map.get("MINI8_SAMPLING_CONFIG", "")
        sample_preset = "mini" if sampling_raw.endswith("sampling.yml") else (
            "daily" if "daily.yml" in sampling_raw else "extended"
        )

        seeded_ids = []
        order = 0
        for target in suite.get("targets") or []:
            if not isinstance(target, dict) or not target.get("enabled"):
                continue
            subject_id = str(target.get("subject_id") or "")
            if subject_id not in subject_catalog():
                continue
            tid = str(target.get("id") or "")
            config_group = str(target.get("config_group") or tid)
            subject_name = str(target.get("subject_name") or subject_id)
            cutoff = int(target.get("primary_cutoff") or defaults_cfg.get("primary_cutoff") or 50)
            sp = target.get("system_params") or {}
            env_choice = environments.default_environment(subject_id, bench)
            if subject_id == "agent_memory":
                preferred_img = env_map.get("MINI8_BACKEND_IMAGE", "")
                if preferred_img and preferred_img in environments.profiles().get("backends", {}):
                    env_choice["backend_image"] = preferred_img
                payload = {
                    **DEFAULT,
                    "subject_id": "agent_memory",
                    "name": f"{subject_name} · {config_group}",
                    "sample": sample_preset,
                    "endpoint": endpoint,
                    "model": model,
                    "max_tokens": max_tokens,
                    "workers": workers,
                    "cutoff": cutoff,
                    "engine": str(sp.get("engine") or DEFAULT_ENGINE),
                    "infer": bool(sp.get("infer", True)),
                    "classifier": str(sp.get("classifier") or "llm"),
                    "rewrite": bool(sp.get("query_rewrite_enabled", False)),
                    "overrides": {},
                    "cache": {"llm": True, "embedding": True},
                    "cache_scope": "shared",
                    "backend_mode": backend_mode,
                    "environment": env_choice,
                    "sut_source": {
                        "repo_url": str(target.get("repository") or sut_source.OFFICIAL_SUT_REPO),
                        "ref": sut_source.OFFICIAL_SUT_BRANCH,
                    },
                    "daily_routine": True,
                    "routine_target_id": tid,
                    "routine_config_group": config_group,
                }
            else:
                fields = COMPETITOR_FIELDS[subject_id]
                payload = {
                    "subject_id": subject_id,
                    "name": f"{subject_name} · {config_group}",
                    "sample": sample_preset,
                    "endpoint": endpoint,
                    "model": model,
                    "max_tokens": max_tokens,
                    "cutoff": cutoff,
                    "cache": {"llm": True, "embedding": True},
                    "cache_scope": "shared",
                    "environment": env_choice,
                    "system_params": {k: sp[k] for k in fields if k in sp},
                    "daily_routine": True,
                    "routine_target_id": tid,
                    "routine_config_group": config_group,
                }
            created = create(root, payload, bench, created_by="system-seed", allow_local_sut=allow_local_sut)
            created["routine_order"] = order
            write_json(root / created["id"] / "task.json", created)
            seeded_ids.append(created["id"])
            order += 1
        write_json(seed_marker, {"seeded_at": now(), "task_ids": seeded_ids})
        return list_routine_configs(root)


def set_daily_routine(folder, enabled: bool) -> dict:
    if type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值")
    with lock_task(folder):
        task = read_task(folder)
        if task["status"] != "draft":
            raise Conflict("仅草稿或例行配置可加入/移出每日例行，已运行任务请先复制为新配置")
        task["daily_routine"] = enabled
        _ensure_routine_identity(task)
        write_json(folder / "task.json", task)
    return task


def delete_draft(folder) -> dict:
    with lock_task(folder):
        task = read_task(folder)
        if task["status"] != "draft":
            raise Conflict("仅未运行的草稿或例行配置允许删除")
        task_id = task["id"]
    shutil.rmtree(folder)
    return {"deleted": True, "id": task_id}


def delete_task(folder, *, reports_root=None) -> dict:
    """Delete a non-running standalone console task (draft, succeeded, failed, or interrupted)."""
    live = inspect_task(folder, reports_root=reports_root)
    if live.get("daily_batch_id"):
        raise Conflict("该任务属于批次运行记录，请在批次行执行删除")
    if live.get("status") in {"running", "queued"}:
        raise Conflict("运行中或排队中的任务禁止删除，请先停止任务")
    with lock_task(folder):
        task = read_task(folder)
        if task.get("daily_batch_id"):
            raise Conflict("该任务属于批次运行记录，请在批次行执行删除")
        if task.get("status") in {"running", "queued"}:
            raise Conflict("运行中或排队中的任务禁止删除，请先停止任务")
        task_id = task["id"]
        status = live.get("status") or task.get("status")
    shutil.rmtree(folder)
    return {"deleted": True, "id": task_id, "status": status}


def lock_task(folder):
    lock = (folder / ".lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock.close()
        raise Conflict("任务正在执行或保存") from exc
    return lock


def _is_file_locked_ro(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with path.open("r+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def _extract_task_cache_stats(run: Path, *, report: dict | None = None, is_running: bool = False) -> dict:
    """Return compact LLM/Embedding cache hit summary for a task run directory."""
    from . import daily_trigger

    if isinstance(report, dict):
        summary = daily_trigger._cache_summary_from_report_section(report.get("6_cache_hit_rate_stats"))
        if summary:
            return summary
    if not is_running:
        report_path = run / "daily_eval_report.json"
        if report_path.is_file():
            rep_doc = daily_trigger.read_daily_report_summary(report_path)
            if isinstance(rep_doc, dict):
                summary = daily_trigger._cache_summary_from_report_section(
                    rep_doc.get("6_cache_hit_rate_stats")
                )
                if summary:
                    return summary
    return daily_trigger._read_cache_summary(run)


def _reconcile_daily_report(task: dict, run: Path) -> bool:
    report_path = run / "daily_eval_report.json"
    if not report_path.is_file():
        return False
    try:
        report = read_json(report_path)
        acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
        completed = acc.get("succeeded_questions")
        score = acc.get("overall_mean_score_percent")
        has_report = (run / "daily_eval_report.html").is_file()
        s1 = report.get("1_test_subject") or {}
        finished_at = s1.get("finished_at") or now()
        started_at = s1.get("started_at") or task.get("started")
        run_status = read_json(run / "run-status.json") if (run / "run-status.json").is_file() else {}
        complete = has_report and completed == task.get("planned")
        cache_stats = _extract_task_cache_stats(run, report=report, is_running=False)
        task.update(
            status="succeeded" if complete else "interrupted",
            started=started_at,
            ended=finished_at,
            completed=completed,
            score=score,
            has_report=has_report,
            detail="" if complete else str(run_status.get("note") or "评测已结束并生成部分报告。"),
        )
        if cache_stats:
            task["cache_stats"] = cache_stats
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _live_completed_count(run: Path) -> int | None:
    identity = run / "mini8-run.json"
    db = run / "runtime/run_store.sqlite3"
    if identity.is_file() and db.is_file():
        try:
            store = EvaluationJobStore(RunStore(db, read_only=True), read_only=True)
            jobs = store.list_jobs(read_json(identity)["run_id"])
            return sum(job.kind == "query_eval" and job.status == "succeeded" for job in jobs)
        except (sqlite3.OperationalError, OSError, ValueError, KeyError):
            return None
    scores_dir = run / "scores"
    if scores_dir.is_dir():
        done = 0
        for res_path in scores_dir.glob("*/*/result.json"):
            try:
                doc = read_json(res_path)
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict):
                st = str(doc.get("status") or "").strip().lower()
                if st in {"succeeded", "ok", "passed"} or (not st and doc.get("score") is not None):
                    done += 1
        return done
    return None


def _resolve_bridged_ended_at(run: Path, task: dict, run_status: dict, raw_state: str) -> str:
    """Resolve terminal timestamp without using stale 'running'/'preflight' run-status updated_at."""
    status_updated = str(run_status.get("updated_at") or "").strip()
    if raw_state not in {"", "running", "preflight"} and status_updated:
        return status_updated
    index_path = run.parent / "daily-suite-index.json"
    if index_path.is_file():
        try:
            doc = read_json(index_path)
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, dict):
            target_id = str(task.get("daily_target_id") or "")
            for row in doc.get("reports") or ():
                if not isinstance(row, dict):
                    continue
                if row.get("output_dir") != run.name and (not target_id or row.get("target_id") != target_id):
                    continue
                finished = str(row.get("finished_at") or "").strip()
                if finished:
                    return finished
                elapsed = row.get("elapsed_seconds")
                started_raw = str(run_status.get("started_at") or task.get("started") or "").strip()
                if (
                    started_raw
                    and isinstance(elapsed, (int, float))
                    and not isinstance(elapsed, bool)
                    and elapsed >= 0
                ):
                    try:
                        started_dt = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
                        return (started_dt + timedelta(seconds=float(elapsed))).isoformat(timespec="seconds")
                    except ValueError:
                        pass
                break
    return now()


def _inspect_daily_bridged_task(folder: Path, task: dict, reports_root: Path | None) -> dict:
    run_link = folder / "run"
    run = run_link.resolve(strict=False)
    batch_id = str(task.get("daily_batch_id") or "")
    target_id = str(task.get("daily_target_id") or run.name)
    run_dir_name = str(task.get("daily_run_dir") or "")
    if reports_root is not None:
        base_reports = Path(reports_root).resolve()
        if batch_id and not run.is_dir():
            for cand_name in (run_dir_name, target_id):
                if cand_name:
                    candidate = base_reports / batch_id / cand_name
                    if candidate.is_dir():
                        run = candidate
                        break
        suite_lock_path = base_reports / ".daily-suite.lock"
        console_active_lock_path = base_reports / ".console-daily-active.lock"
    else:
        suite_lock_path = run.parent.parent / ".daily-suite.lock"
        console_active_lock_path = run.parent.parent / ".console-daily-active.lock"

    target_locked = _is_file_locked_ro(run / ".daily-run.lock")
    suite_locked = _is_file_locked_ro(suite_lock_path) or _is_file_locked_ro(console_active_lock_path)
    run_status = {}
    if (run / "run-status.json").is_file():
        try:
            raw_st = read_json(run / "run-status.json")
            if isinstance(raw_st, dict):
                run_status = raw_st
        except (OSError, ValueError):
            run_status = {}

    if not target_locked and (run / "daily_eval_report.json").is_file():
        if _reconcile_daily_report(task, run):
            write_json(folder / "task.json", task)
            return task

    raw_state = str(run_status.get("state") or "").strip().lower()
    competitor_active = (
        suite_locked
        and not target_locked
        and raw_state in {"", "running", "preflight"}
        and (
            (run / "scores").is_dir()
            or (run / "retrieval").is_dir()
            or (run / "identity.json").is_file()
        )
    )
    target_active = target_locked or (suite_locked and raw_state in {"preflight", "running"}) or competitor_active
    if target_active:
        changed = task["status"] != "running"
        task["status"] = "running"
        if not task.get("started"):
            task["started"] = str(run_status.get("started_at") or now())
            changed = True
        completed = _live_completed_count(run)
        if completed is not None:
            task["completed"] = completed
        if changed:
            write_json(folder / "task.json", task)
        return task

    if suite_locked:
        if task["status"] != "queued":
            task["status"] = "queued"
            write_json(folder / "task.json", task)
        return task

    if task["status"] in {"running", "queued"}:
        if _reconcile_daily_report(task, run):
            write_json(folder / "task.json", task)
            return task
        ended_at = _resolve_bridged_ended_at(run, task, run_status, raw_state)
        if raw_state == "failed":
            task.update(
                status="failed",
                ended=ended_at,
                detail=str(run_status.get("note") or "评测执行失败，请查看日志。"),
            )
        else:
            task.update(
                status="interrupted",
                ended=ended_at,
                detail=str(
                    run_status.get("note")
                    or (
                        "在轮到该目标前例行批次已结束。"
                        if task["status"] == "queued"
                        else "执行进程已退出，可以复制配置后重新运行。"
                    )
                ),
            )
        write_json(folder / "task.json", task)
    return task


def inspect_task(folder, *, reports_root=None):
    task = read_task(folder)
    if task.get("daily_batch_id") and task["status"] in {"running", "queued"}:
        return _inspect_daily_bridged_task(folder, task, reports_root)
    if task["status"] == "running":
        try:
            lock = lock_task(folder)
        except Conflict:
            run = folder / "run"
            if task["config"].get("access_mode") == "mcp":
                task["mcp_services"] = []
                for metadata in sorted((run / "runtime/mcp").glob("*/endpoint.json")):
                    private_file = metadata.with_name("connection.json")
                    if private_file.is_file():
                        info = read_json(metadata)
                        task["mcp_services"].append({"endpoint": info["endpoint"], "scope": info["scope"],
                                                     "connection_file": str(private_file)})
            completed = _live_completed_count(run)
            if completed is not None:
                task["completed"] = completed
            live_cache = _extract_task_cache_stats(run, is_running=True)
            if live_cache:
                task["cache_stats"] = live_cache
            return task
        with lock:
            task = read_task(folder)
            if task["status"] == "running":
                run = folder / "run"
                if not _reconcile_daily_report(task, run):
                    task.update(status="interrupted", ended=now(), detail="执行进程已退出，可以复制配置后重新运行。")
                write_json(folder / "task.json", task)
    if task.get("has_report") and not task.get("cache_stats"):
        run = (folder / "run").resolve(strict=False)
        if run.is_dir():
            cached = _extract_task_cache_stats(run, is_running=False)
            if cached:
                task["cache_stats"] = cached
    return task


def save(folder, payload, bench=None, *, allow_local_sut=False):
    clean_payload, daily_routine, routine_tid, routine_group = _pop_routine_fields(payload)
    with lock_task(folder):
        task = read_task(folder)
        if task["status"] != "draft":
            raise Conflict("任务已启动，配置已冻结")
        cfg = config_from_json(clean_payload, bench, default_cache=task["config"]["cache"],
                               default_engine=task["config"].get("engine", DEFAULT_ENGINE),
                               allow_local_sut=allow_local_sut)
        task.update(config=cfg, planned=sample_count(cfg["sample"]))
        if daily_routine is not None:
            task["daily_routine"] = daily_routine
        _ensure_routine_identity(task, target_id=routine_tid, config_group=routine_group)
        write_json(folder / "task.json", task)
    return task


def active_running_count(root, *, exclude_id=None, reports_root=None):
    count = 0
    for task_file in root.glob("*/task.json"):
        ident = task_file.parent.name
        if not ID.fullmatch(ident) or ident == exclude_id:
            continue
        try:
            task = read_json(task_file)
        except (OSError, ValueError):
            continue
        if task.get("status") != "running" or task.get("daily_batch_id"):
            continue
        try:
            lock = lock_task(task_file.parent)
        except Conflict:
            count += 1
        else:
            lock.close()
    if reports_root is not None:
        base_rep = Path(reports_root)
        if _is_file_locked_ro(base_rep / ".daily-suite.lock") or _is_file_locked_ro(
            base_rep / ".console-daily-active.lock"
        ):
            count += 1
    return count


def _check_external_port_conflicts(root, cfg, *, exclude_id=None):
    if cfg.get("subject_id", "agent_memory") != "agent_memory":
        return
    if cfg.get("backend_mode", "external") != "external":
        return
    want_ports = {
        "Redis": cfg.get("redis_port"),
        "Elasticsearch": cfg.get("es_port"),
        "Milvus": cfg.get("milvus_port"),
    }
    for task_file in root.glob("*/task.json"):
        ident = task_file.parent.name
        if not ID.fullmatch(ident) or ident == exclude_id:
            continue
        try:
            other = read_json(task_file)
        except (OSError, ValueError):
            continue
        if other.get("status") != "running" or other.get("daily_batch_id"):
            continue
        ocfg = other.get("config") or {}
        if ocfg.get("subject_id", "agent_memory") != "agent_memory" or ocfg.get("backend_mode", "external") != "external":
            continue
        try:
            lock = lock_task(task_file.parent)
        except Conflict:
            other_ports = {
                "Redis": ocfg.get("redis_port"),
                "Elasticsearch": ocfg.get("es_port"),
                "Milvus": ocfg.get("milvus_port"),
            }
            clashes = [f"{name}:{port}" for name, port in want_ports.items() if port and other_ports.get(name) == port]
            if clashes:
                raise Conflict(
                    f"外部存储端口冲突（{', '.join(clashes)} 已被运行中的任务 {ocfg.get('name') or ident[:8]} 占用），"
                    "请更换端口或改用 ephemeral-docker 隔离容器。"
                )
        else:
            lock.close()


def freeze_task_config(folder, cfg, metadata=None):
    metadata = dict(metadata or {})
    subject = cfg.get("subject_id", "agent_memory")
    document = cfg.get("native_config")
    if document is None and subject == "agent_memory":
        if cfg.get("sdk_profile"):
            document = deepcopy(cfg["sdk_profile"])
            document.setdefault("globals", {})["add_infer"] = cfg["infer"]
            from .memory_overrides import apply_engine
            params = document.get("engine", {}).get("default", {}).get("params", {})
            apply_engine(document, cfg["engine"])
            document["engine"]["default"]["params"].update(params)
            native_profiles.complete_instances(document)
        else:
            document = native_profiles.from_method(cfg.get("canonical_profile") or cfg)
    if document is None:
        document = cfg["system_params"]
    metadata["config_snapshot"] = native_profiles.freeze(
        folder, metadata.get("system_profile_name") or cfg["name"], native_profiles.validate(document, subject))
    return metadata


def start(
    folder,
    script,
    credential,
    bench,
    expected_config,
    sut,
    revision,
    *,
    service_keys=None,
    max_concurrent=0,
    allow_local_sut=False,
    reports_root=None,
):
    with lock_task(folder) as lock:
        task = read_json(folder / "task.json")
        cfg = config_from_json(expected_config, bench, allow_local_sut=allow_local_sut)
        native = cfg.get("sdk_profile")
        selected = dict(sdk.flatten(native)) if native else {}
        selected.update((cfg.get("canonical_profile") or {}).get("overrides", {}))
        sdk.canvas_features.check_environment(selected, os.environ)
        if task["status"] != "draft" or config_from_json(
            task["config"], bench, allow_local_sut=allow_local_sut
        ) != cfg:
            raise Conflict("任务状态或配置已变更，请刷新后确认")
        if max_concurrent and max_concurrent > 0:
            active = active_running_count(folder.parent, exclude_id=task["id"], reports_root=reports_root)
            if active >= max_concurrent:
                raise Conflict(f"当前已有 {active} 个任务/例行正在运行（并发上限 {max_concurrent}），请等待完成后再启动")
        _check_external_port_conflicts(folder.parent, cfg, exclude_id=task["id"])
        profile = cfg.get("sdk_profile")
        if profile:
            sdk.bind(profile, cfg, os.environ)
            if not profile["globals"]["llm_api_key"]:
                credential = "no-auth"
        if not credential:
            raise ValueError("该模型地址需要 API Key")
        is_agent_memory = cfg.get("subject_id", "agent_memory") == "agent_memory"
        src_cfg = cfg.get("sut_source") if is_agent_memory else None
        resolved_source = None
        is_custom_src = sut_source.is_custom_sut_source(src_cfg)
        if is_agent_memory and (is_custom_src or sut_source.has_remote_origin(sut)):
            resolved_source = sut_source.resolve_sut_source(
                bench,
                src_cfg["repo_url"] if is_custom_src else sut_source.OFFICIAL_SUT_REPO,
                src_cfg["ref"] if is_custom_src else sut_source.OFFICIAL_SUT_BRANCH,
                allow_local=allow_local_sut,
                materialize=True,
                base_sut=sut,
            )
            effective_sut = Path(resolved_source["checkout_dir"])
            effective_revision = resolved_source["commit"]
        else:
            if sut_revision(sut) != revision:
                raise Conflict("SUT 源码已变更，请重新启动控制台确认版本")
            effective_sut = sut
            effective_revision = revision

        python = environments.interpreter_info(bench, cfg["environment"]["python_env"])
        if not python["installed"] or not environments.python_path(bench, "daily").is_file():
            raise ValueError("本机依赖目录缺少所选环境或日评解释器")
        task.update(status="running", started=now(), sut_revision=effective_revision, config=cfg,
                    launch_environment={**cfg["environment"], "launch_node": socket.gethostname(),
                                        "python_version": python["version"]})
        task["profile_metadata"] = freeze_task_config(folder / "run", cfg, task.get("profile_metadata"))
        if resolved_source is not None:
            task["sut_source_resolved"] = {
                "repo_url": resolved_source["repo_url"],
                "repo_label": resolved_source["repo_label"],
                "ref": resolved_source["ref"],
                "sut_branch": resolved_source["sut_branch"],
                "sut_mr": resolved_source["sut_mr"],
                "commit": resolved_source["commit"],
                "short_commit": resolved_source["short_commit"],
                "subject": resolved_source["subject"],
                "is_official_main": resolved_source["is_official_main"],
                "deps_changed": resolved_source["deps_changed"],
                "deps_warning": resolved_source["deps_warning"],
            }
        write_json(folder / "task.json", task)
        env = {k: v for k, v in os.environ.items()
               if k not in {"MINI8_PROVIDER_KEYS", "MINI8_PROVIDER_KEYS_FILE", "MINI8_RECOVERY_SOURCE", "MINI8_RECOVERY_HISTORIES"}}
        env.update(API_KEY=credential, JUDGE_API_KEY=credential, MINI8_PROVIDER_KEY=credential)
        if profile:
            service_keys = service_keys or {}
            env["EMBED_API_KEY"] = (service_keys.get("embedding") if profile["globals"]["embedder_api_key"] else None) or "no-auth"
            rank_params = profile["reranker"]["default"]["params"]
            env["MINI8_RERANK_KEY"] = (service_keys.get("reranker") if rank_params["reranker_api_key"] else None) or "no-auth"
        if isinstance(task.get("model_profile"), dict):
            cred_env = profiles.effective_credential_env(os.environ, bench=bench)
            resolved_keys = profiles.resolve_model_profile_credentials(
                task["model_profile"],
                cred_env,
                fallback_credential=credential,
                ephemeral_keys=service_keys,
            )
            if resolved_keys.get("api_key"):
                env["API_KEY"] = resolved_keys["api_key"]
                env["MINI8_PROVIDER_KEY"] = resolved_keys["api_key"]
            if resolved_keys.get("qa_api_key"):
                env["QA_API_KEY"] = resolved_keys["qa_api_key"]
            if resolved_keys.get("judge_api_key"):
                env["JUDGE_API_KEY"] = resolved_keys["judge_api_key"]
            if resolved_keys.get("embedding_api_key"):
                env["EMBED_API_KEY"] = resolved_keys["embedding_api_key"]
            if resolved_keys.get("reranker_api_key"):
                env["MINI8_RERANK_KEY"] = resolved_keys["reranker_api_key"]
        try:
            with (folder / "execution.log").open("ab") as log:
                proc = subprocess.Popen(
                    [sys.executable, str(script), "worker", "--task-dir", str(folder), "--bench", str(bench), "--sut", str(effective_sut)],
                    env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True, pass_fds=(lock.fileno(),),
                )
            task["worker_pid"] = proc.pid
            write_json(folder / "task.json", task)
            Thread(target=proc.wait, daemon=True).start()
        except OSError:
            task.update(status="failed", ended=now(), detail="本机无法启动评测进程")
            write_json(folder / "task.json", task)
            raise
    return task


def stop(folder):
    task = read_task(folder)
    if task.get("status") != "running":
        raise Conflict("仅运行中的任务可以停止")
    pid = task.get("worker_pid")
    if type(pid) is not int or pid <= 1:
        raise Conflict("未记录运行进程 ID，请稍后刷新查看状态")
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        raise Conflict("无法向任务进程发送停止信号") from exc
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            lock = lock_task(folder)
        except Conflict:
            time.sleep(0.1)
        else:
            lock.close()
            break
    return inspect_task(folder)


def build_target_entry(
    artifact_dir: Path,
    kit: Path,
    cfg: dict,
    *,
    target_id: str,
    config_group: str,
    description: str = "本地任务控制台",
    backend=None,
    sampling_override: Path | None = None,
    base_suite: dict | None = None,
    artifact_suffix: str = "",
    model_profile: dict | None = None,
    profile_metadata: dict | None = None,
) -> dict:
    """Translate a validated console config into a TargetConfig entry for daily_runner/run.py."""
    local = Path(kit) / "local-mini8"
    suite = deepcopy(base_suite) if base_suite is not None else yaml.safe_load((local / "daily_suite.yml").read_text())
    subject = cfg.get("subject_id", "agent_memory")
    template_target = deepcopy(next(t for t in suite["targets"] if t["subject_id"] == subject and t["enabled"]))
    cache = cfg.get("cache", HISTORICAL_CACHE)
    cache_scope = cfg.get("cache_scope", "isolated")
    active_cache_mode = "read-only" if cache_scope == "shared_ro" else "read-write"
    template_target.setdefault("cache", {}).update(
        {f"{key}_cache_mode": active_cache_mode if enabled else "bypass" for key, enabled in cache.items()}
    )
    if sampling_override is not None:
        sampling_path = Path(sampling_override).resolve()
    else:
        sampling_path, document = sampling_contract(kit, cfg["sample"])
        if document is not None:
            fname = f"sampling-{artifact_suffix}.json" if artifact_suffix else "sampling.json"
            sampling_path = Path(artifact_dir) / fname
            write_json(sampling_path, document)
    template_target.update(
        id=target_id,
        enabled=True,
        config_group=config_group,
        description=description or cfg.get("name") or config_group,
        sampling_config=str(sampling_path),
        cutoffs=[cfg["cutoff"]],
        primary_cutoff=cfg["cutoff"],
        llm={"model": cfg["model"], "endpoint": cfg["endpoint"], "max_tokens": cfg["max_tokens"]},
    )
    if subject == "agent_memory":
        feature_arm = (
            "baseline"
            if config_group == "baseline_top50"
            else ("infer_false" if config_group == "infer_false_keyword_top50" else "console")
        )
        template_target.update(
            workers=cfg["workers"],
            system_params={
                "access_mode": cfg.get("access_mode", "sdk"),
                "engine": validate_engine(cfg.get("engine", "in_memory")),
                "infer": cfg["infer"],
                "classifier": cfg["classifier"],
                "query_rewrite_enabled": cfg["rewrite"],
                "feature_arm": feature_arm,
                "memory_overrides": active_overrides(cfg),
                **(
                    {"canonical_profile": cfg["canonical_profile"]}
                    if isinstance(cfg.get("canonical_profile"), dict)
                    else {}
                ),
            },
        )
        if cfg.get("sdk_profile"):
            doc = cfg["sdk_profile"]
            llm, embedding, bindings = sdk.bind(doc, cfg, os.environ)
            if backend is not None:
                bhost = getattr(backend, "host", "127.0.0.1") or "127.0.0.1"
                bindings["storage"] = {
                    "REDIS_URL": f"redis://{bhost}:{backend.redis_port}",
                    "ES_HOSTS": f"http://{bhost}:{backend.es_port}",
                    "MEM2_MILVUS_URI": f"http://{bhost}:{backend.milvus_port}",
                }
            template_target.update(llm=llm, embedding=embedding)
            template_target["system_params"].pop("memory_overrides", None)
            public_profile = {"profile": doc, "bindings": bindings}
            prof_name = f"sdk-profile-{artifact_suffix}.json" if artifact_suffix else "sdk-profile.json"
            write_json(Path(artifact_dir) / prof_name, public_profile)
            sdk_params = {
                "sdk_profile_digest": sdk.digest(public_profile),
                "schema_temporal_enabled": doc["globals"]["schema_temporal_enabled"],
            }
            if artifact_suffix:
                sdk_params["sdk_profile_file"] = prof_name
            template_target["system_params"].update(sdk_params)
    else:
        template_target["system_params"].update(cfg["system_params"])
    if isinstance(model_profile, dict) and isinstance(model_profile.get("roles"), dict):
        roles = model_profile["roles"]
        main_llm = roles.get("construction_llm") or {}
        qa_llm = roles.get("qa_llm") or {}
        judge_llm = roles.get("judge_llm") or {}
        emb = roles.get("embedding") or {}
        if main_llm.get("model") and main_llm.get("base_url"):
            template_target["llm"] = {
                "model": main_llm["model"],
                "endpoint": main_llm["base_url"],
                "max_tokens": int(main_llm.get("max_tokens", cfg["max_tokens"])),
                "temperature": float(main_llm.get("temperature", 0.0)),
                "thinking_enabled": bool(main_llm.get("thinking_enabled", False)),
                "reasoning_effort": str(main_llm.get("reasoning_effort") or ""),
                "rpm": float(main_llm.get("rpm", 45.0)),
                "attempt_timeout_seconds": float(main_llm.get("timeout_seconds", 180.0)),
                "deadline_seconds": max(float(main_llm.get("timeout_seconds", 180.0)), 245.0),
                "qa_timeout_seconds": float(qa_llm.get("timeout_seconds", main_llm.get("timeout_seconds", 180.0))),
            }
        if qa_llm.get("model") and qa_llm.get("base_url"):
            template_target["qa_llm"] = {
                "model": qa_llm["model"],
                "endpoint": qa_llm["base_url"],
                "max_tokens": int(qa_llm.get("max_tokens", cfg["max_tokens"])),
                "temperature": float(qa_llm.get("temperature", 0.0)),
                "thinking_enabled": bool(qa_llm.get("thinking_enabled", False)),
                "reasoning_effort": str(qa_llm.get("reasoning_effort") or ""),
                "rpm": float(qa_llm.get("rpm", 45.0)),
            }
        if judge_llm.get("model") and judge_llm.get("base_url"):
            template_target["judge_llm"] = {
                "model": judge_llm["model"],
                "endpoint": judge_llm["base_url"],
                "max_tokens": int(judge_llm.get("max_tokens", cfg["max_tokens"])),
                "temperature": float(judge_llm.get("temperature", 0.0)),
                "thinking_enabled": bool(judge_llm.get("thinking_enabled", False)),
                "reasoning_effort": str(judge_llm.get("reasoning_effort") or ""),
                "rpm": float(judge_llm.get("rpm", 45.0)),
            }
        if emb.get("model") and emb.get("base_url"):
            template_target["embedding"] = {
                "model": emb["model"],
                "endpoint": emb["base_url"],
                "dimensions": int(emb.get("dimensions", 1024)),
                "attempt_timeout_seconds": float(emb.get("timeout_seconds", 120.0)),
                "deadline_seconds": max(float(emb.get("timeout_seconds", 120.0)), 245.0),
            }
    if isinstance(profile_metadata, dict) and profile_metadata:
        template_target["profile_metadata"] = dict(profile_metadata)
    thinking = (cfg.get("canonical_profile") or {}).get("overrides", {}).get("globals.evaluation_llm_thinking", "inherit")
    if thinking != "inherit":
        template_target["llm"]["thinking_enabled"] = thinking == "enabled"
        if thinking == "disabled":
            template_target["llm"]["reasoning_effort"] = ""
    return template_target


def write_suite(folder, kit, cfg, *, backend=None, model_profile=None, profile_metadata=None):
    local = kit / "local-mini8"
    suite = yaml.safe_load((local / "daily_suite.yml").read_text())
    subject = cfg.get("subject_id", "agent_memory")
    target = build_target_entry(
        folder,
        kit,
        cfg,
        target_id="console",
        config_group="console",
        description="本地任务控制台",
        backend=backend,
        base_suite=suite,
        model_profile=model_profile,
        profile_metadata=profile_metadata,
    )
    if subject == "agent_memory":
        suite["targets"] = [target]
    else:
        prep = next(t for t in suite["targets"] if t["subject_type"] == "agent_memory")
        prep.update(id="fixtures", sampling_config=target["sampling_config"], workers=1, enabled=False)
        suite["targets"] = [prep, target]
    path = folder / "suite.json"
    write_json(path, suite)  # JSON is a YAML document accepted by load_suite_config.
    return path


def sut_revision(sut):
    if not (sut / "jiuwen_memory/api").is_dir():
        raise ValueError("需要指定包含 jiuwen_memory/api 的 Agent Memory 源码目录")
    changes = subprocess.check_output(["git", "-C", str(sut), "status", "--porcelain"], text=True)
    if changes.strip():
        raise ValueError("Agent Memory 工作区有未提交的改动")
    return subprocess.check_output(["git", "-C", str(sut), "rev-parse", "HEAD"], text=True).strip()


def sut_tags(sut, revision):
    return subprocess.check_output(
        ["git", "-C", str(sut), "tag", "--sort=refname", "--points-at", revision], text=True
    ).splitlines()


def _load_ephemeral_backend(kit):
    local_dir = str(kit / "local-mini8")
    if local_dir not in sys.path:
        sys.path.insert(0, local_dir)
    from backend_container import ephemeral_backend

    return ephemeral_backend


def execute(folder, kit, bench, sut):
    from contextlib import nullcontext

    task = read_json(folder / "task.json")
    cfg = task["config"]
    run = folder / "run"
    agent = cfg.get("subject_id", "agent_memory") == "agent_memory"
    frozen = run if agent else folder / "frozen"
    cache_scope = cfg.get("cache_scope", "isolated")
    cache_dir = (bench / "cache") if cache_scope in {"shared", "shared_ro"} else (folder / "cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    backend_mode = cfg.get("backend_mode", "external") if agent else "external"
    use_ephemeral = agent and backend_mode == "ephemeral-docker"
    stopped_by_user = False

    def _handle_sigterm(_signum, _frame):
        nonlocal stopped_by_user
        stopped_by_user = True
        raise KeyboardInterrupt("任务已收到停止信号")

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    if threading_is_main := (os.getpid() > 0):
        try:
            signal.signal(signal.SIGTERM, _handle_sigterm)
        except ValueError:
            prev_sigterm = None
    env = dict(os.environ)
    env.update(
        MINI8_KIT=str(kit), MINI8_SUT=str(sut), MINI8_DATA=str(bench / "datasets"),
        MINI8_SUT_REV=task["sut_revision"],
        MINI8_CACHE_DIR=str(cache_dir), MINI8_BACKEND_MODE="external",
        MINI8_WORK=str(bench / "env"), DAILY_BENCH_ROOT=str(bench), PYTHONUNBUFFERED="1",
        PYTHONPATH=os.pathsep.join(map(str, (kit / "local-mini8", kit / "template", sut))),
    )
    resolved_src = task.get("sut_source_resolved")
    if agent and isinstance(resolved_src, dict):
        env.update(
            MINI8_SUT_REPO=str(resolved_src.get("repo_url") or ""),
            MINI8_SUT_REF=str(resolved_src.get("ref") or ""),
            MINI8_SUT_BRANCH_LABEL=str(resolved_src.get("sut_branch") or ""),
            MINI8_SUT_MR=str(resolved_src.get("sut_mr") or ""),
            MINI8_SUT_NON_PRIMARY="false" if resolved_src.get("is_official_main") else "true",
        )
    if agent and not use_ephemeral:
        env.update(REDIS_PORT=str(cfg["redis_port"]), ES_URL=f"http://127.0.0.1:{cfg['es_port']}",
                   ES_HOSTS=f"http://127.0.0.1:{cfg['es_port']}", MILVUS_LOW=f"http://127.0.0.1:{cfg['milvus_port']}",
                   MILVUS_HIGH=f"http://127.0.0.1:{cfg['milvus_port']}")
    local_env_vals = profiles.load_local_env_values(kit=kit, bench=bench, base_env=env)
    env.setdefault("EMBED_BASE_URL", local_env_vals.get("EMBED_BASE_URL") or "http://127.0.0.1:11434/v1")
    env.setdefault("EMBED_MODEL_NAME", local_env_vals.get("EMBED_MODEL_NAME") or "bge-m3:567m")
    env.setdefault("EMBED_API_KEY", local_env_vals.get("EMBED_API_KEY") or "ollama")
    try:
        selected = cfg.get("environment", environments.default_environment(cfg.get("subject_id", "agent_memory"), bench))
        reuse_lease = None
        reused_seed_dir = None
        snapshot_staging_dir = None
        fp_info = None
        reuse_policy = None
        env.pop("MINI8_REUSED_HISTORY_STORE_DIR", None)
        if use_ephemeral:
            from . import history_store_cache as hsc

            reuse_policy = hsc.resolve_history_store_policy(cache_scope=cache_scope)
            if reuse_policy.allow_read or reuse_policy.allow_write:
                probe_suite = write_suite(
                    folder,
                    kit,
                    cfg,
                    backend=None,
                    model_profile=task.get("model_profile"),
                    profile_metadata=task.get("profile_metadata"),
                )
                probe_env = dict(env)
                if selected.get("backend_image"):
                    probe_env["MINI8_BACKEND_IMAGE"] = str(selected["backend_image"])
                probe_python = str(environments.python_path(bench, "daily"))
                fp_info = hsc.probe_construction_fingerprint(
                    [
                        probe_python,
                        "-B",
                        str(kit / "local-mini8" / "run.py"),
                        "fingerprint",
                        str(run),
                        "--suite-config",
                        str(probe_suite),
                        "--target",
                        "console",
                    ],
                    cwd=kit,
                    env=probe_env,
                )
                if fp_info and fp_info.get("eligible"):
                    if reuse_policy.allow_read:
                        reuse_lease = hsc.lookup_snapshot(
                            cache_dir,
                            str(fp_info["construction_fingerprint"]),
                            sut_commit=str(fp_info.get("sut_commit") or ""),
                            backend_image=str(fp_info.get("backend_image") or ""),
                            expected_history_ids=fp_info.get("history_ids") or (),
                        )
                    if reuse_lease is not None:
                        reused_seed_dir = hsc.copy_snapshot_backend_data(
                            reuse_lease.snapshot,
                            run / ".reused-backend-data",
                        )
                        env["MINI8_REUSED_HISTORY_STORE_DIR"] = str(
                            reuse_lease.snapshot.snapshot_dir
                        )
                    elif reuse_policy.allow_write:
                        snapshot_staging_dir = run / ".history-snapshot-staging"
        backend_ctx = (
            _load_ephemeral_backend(kit)(
                run,
                target_id=f"console-{task['id'][:8]}",
                image=selected.get("backend_image") or None,
                keep_data=snapshot_staging_dir is not None,
                seed_data_dir=reused_seed_dir,
                data_dir_override=snapshot_staging_dir,
            )
            if use_ephemeral
            else nullcontext(None)
        )
        ephemeral_entered = False
        result = None
        try:
            with backend_ctx as ep:
                ephemeral_entered = use_ephemeral
                run_env = {**env, **ep.env_overrides()} if ep is not None else env
                suite_path = write_suite(
                    folder,
                    kit,
                    cfg,
                    backend=ep,
                    model_profile=task.get("model_profile"),
                    profile_metadata=task.get("profile_metadata"),
                )
                local = kit / "local-mini8"
                python = str(environments.python_path(bench, "daily"))
                runner = [python, "-B", str(local / "run.py")]
                options = ["--suite-config", str(suite_path), "--target"]
                prep_cmd = [*runner, "prepare", str(frozen), *options, "console" if agent else "fixtures"]
                mode = "prepare"
                result = subprocess.run(prep_cmd, cwd=kit, env=run_env, check=False)
                if result.returncode == 0:
                    manifest = read_json(frozen / "mini8-selection-manifest.json")
                    if sum(s["query_count"] for s in manifest["sources"].values()) != task["planned"]:
                        raise ValueError("冻结题量与任务配置不同")
                    if agent:
                        run_stages = [("run", [*runner, "run", str(run), *options, "console"])]
                    else:
                        native_python = environments.python_path(bench, selected["python_env"])
                        args = [*options, "console", "--frozen-dir", str(frozen), "--out", str(run)]
                        run_stages = [
                            ("检索", [str(native_python), "-B",
                                    str(local / "competitors/memory_run.py"), *args]),
                            ("评分", [python, "-B", str(local / "competitors/score.py"), *args]),
                        ]
                    for mode, cmd in run_stages:
                        stage_env = run_env
                        if mode == "检索" and selected["python_env"] != "daily":
                            # The bench keeps native extensions in a second venv of the same Python version.
                            base_lib = Path(python).parents[1] / "lib"
                            shared = [p for p in base_lib.glob("python*/site-packages")
                                      if (native_python.parents[1] / "lib" / p.relative_to(base_lib)).is_dir()]
                            stage_env = {**run_env, "PYTHONPATH": os.pathsep.join([run_env["PYTHONPATH"], *map(str, shared)])}
                        result = subprocess.run(cmd, cwd=kit, env=stage_env, check=False)
                        if result.returncode:
                            break
        finally:
            if reuse_lease is not None:
                reuse_lease.close()
            if reused_seed_dir is not None and reused_seed_dir.exists():
                shutil.rmtree(reused_seed_dir, ignore_errors=True)
            if (
                snapshot_staging_dir is not None
                and fp_info is not None
                and reuse_policy is not None
                and reuse_policy.allow_write
                and not stopped_by_user
            ):
                try:
                    from . import history_store_cache as hsc

                    ident_path = run / "mini8-run.json"
                    if ident_path.is_file():
                        ident_doc = read_json(ident_path)
                        hsc.publish_snapshot(
                            cache_dir,
                            construction_fingerprint=str(fp_info["construction_fingerprint"]),
                            sut_commit=str(fp_info.get("sut_commit") or ""),
                            backend_image=str(fp_info.get("backend_image") or ""),
                            source_run_id=str(ident_doc.get("run_id") or ""),
                            run_dir=run,
                            backend_data_dir=snapshot_staging_dir,
                            expected_history_ids=fp_info.get("history_ids") or (),
                            policy=reuse_policy,
                            move_backend_data=True,
                        )
                except (OSError, ValueError):
                    pass
            if snapshot_staging_dir is not None and snapshot_staging_dir.exists():
                shutil.rmtree(snapshot_staging_dir, ignore_errors=True)
            if ephemeral_entered:
                task["ephemeral_backend_destroyed"] = True
        report_path = run / "daily_eval_report.json"
        if report_path.is_file():
            report = read_json(report_path)
            if not agent:
                task["subject_revision"] = report.get("1_test_subject", {}).get("commit")
            acc = report["3_question_results_and_accuracy"]["overall_accuracy"]
            task.update(completed=acc["succeeded_questions"], score=acc["overall_mean_score_percent"],
                        has_report=(run / "daily_eval_report.html").is_file())
        complete = result.returncode == 0 and task["has_report"] and task["planned"] == task["completed"]
        task.update(status="succeeded" if complete else "failed",
                    detail="" if complete else f"{mode} 阶段未完成（退出码 {result.returncode}），请查看本次任务的 execution.log。")
    except KeyboardInterrupt:
        task.update(
            status="interrupted",
            detail="任务已手动停止，相关临时容器已清理。" if stopped_by_user else "任务已中断。",
        )
    except Exception as exc:
        err_msg = str(exc).strip()
        task.update(
            status="failed",
            detail=(
                f"本地执行失败（{type(exc).__name__}：{err_msg[:180]}），请查看 execution.log。"
                if err_msg
                else f"本地执行失败（{type(exc).__name__}），请查看 execution.log。"
            ),
        )
        import traceback
        traceback.print_exc()
    finally:
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError:
                pass
        task["ended"] = now()
        write_json(folder / "task.json", task)
    return 0 if task["status"] == "succeeded" else 1


def launch_from_profile(
    root: Path,
    script: Path,
    credential: str,
    bench: Path,
    sut: Path,
    revision: str,
    *,
    system_profile: dict,
    model_profile: dict,
    sample,
    sut_source_cfg=None,
    runtime=None,
    service_keys=None,
    created_by: str = "",
    max_concurrent: int = 0,
    allow_local_sut: bool = False,
    reports_root=None,
    name_override: str = "",
) -> dict:
    """Compile the 4 orthogonal launch dimensions into a frozen single task and start it."""
    compiled = profiles.compile_profile_to_console_config(
        system_profile,
        model_profile,
        sample=sample,
        sut_source_cfg=sut_source_cfg,
        runtime=runtime,
        bench=bench,
        name_override=name_override,
        allow_local=allow_local_sut,
        task_root=root,
    )
    meta = profiles.profile_metadata_for_target(system_profile, model_profile)
    created = create(
        root,
        compiled,
        bench,
        created_by=created_by,
        allow_local_sut=allow_local_sut,
    )
    folder = task_dir(root, created["id"])
    try:
        with lock_task(folder):
            task_doc = read_json(folder / "task.json")
            task_doc["profile_metadata"] = meta
            task_doc["model_profile"] = deepcopy(model_profile)
            task_doc["system_profile_id"] = meta["system_profile_id"]
            task_doc["system_profile_revision"] = meta["system_profile_revision"]
            task_doc["config_fingerprint"] = meta["config_fingerprint"]
            task_doc["model_profile_id"] = meta["model_profile_id"]
            task_doc["judge_model_fingerprint"] = meta["judge_model_fingerprint"]
            write_json(folder / "task.json", task_doc)
        cred_env = profiles.effective_credential_env(os.environ, bench=bench)
        resolved_keys = profiles.resolve_model_profile_credentials(
            model_profile,
            cred_env,
            fallback_credential=credential,
            ephemeral_keys=service_keys,
        )
        effective_cred = resolved_keys.get("api_key") or credential
        return start(
            folder,
            script,
            effective_cred,
            bench,
            created["config"],
            sut,
            revision,
            service_keys=service_keys,
            max_concurrent=max_concurrent,
            allow_local_sut=allow_local_sut,
            reports_root=reports_root,
        )
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
