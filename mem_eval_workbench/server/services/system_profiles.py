"""SystemProfile CRUD, validation, native YAML sync, diffing, and sweep preview."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from mem_eval.engine import method_profile as mp
from mem_eval_workbench.server.services import memory_overrides as overrides_mod
from mem_eval_workbench.server.services import native_profiles as native
from mem_eval_workbench.server.services import profile_assembly as assembly
from mem_eval_workbench.server.services.profile_store import (
    COMPETITOR_FIELDS,
    FORBIDDEN_SYSTEM_METHOD_KEYS,
    MAX_PROFILE_HISTORY,
    SYSTEM_PROFILE_SCHEMA_VERSION,
    atomic_write_json,
    canonical_sha256,
    file_lock,
    locate_daily_suite_path,
    normalize_slug,
    now_iso,
    read_json_file,
    validate_int_range,
    validate_non_empty_name,
    validate_slug_id,
)


@dataclass(frozen=True)
class SystemProfileSaveOptions:
    """Optional contextual metadata when persisting a SystemProfile."""

    profile_id: str | None = None
    kit: Path | None = None
    sut: Path | None = None
    created_by: str = ""
    extra_specs: Mapping[str, Any] | None = None


def _system_profiles_dir(root: Path) -> Path:
    return Path(root) / "system-profiles"


def _native_files_dir(root: Path) -> Path:
    return _system_profiles_dir(root) / "native"


def _validate_competitor_method(subject_id: str, raw_method: Any) -> dict[str, Any]:
    if not isinstance(raw_method, Mapping):
        raise ValueError("竞品方案缺少 method.system_params 配置")
    raw_params = raw_method.get("system_params", raw_method)
    if not isinstance(raw_params, Mapping):
        raise ValueError("竞品方案 system_params 必须是对象")
    fields = COMPETITOR_FIELDS[subject_id]
    cleaned: dict[str, Any] = {}
    for key, spec in fields.items():
        if key not in raw_params:
            raise ValueError(f"竞品方案缺少参数 {key}")
        val = raw_params[key]
        if len(spec) == 1:
            if not isinstance(val, bool):
                raise ValueError(f"{spec[0]} 需要布尔值")
            cleaned[key] = val
        else:
            cleaned[key] = validate_int_range(val, str(spec[0]), int(spec[1]), int(spec[2]))
    return {"system_params": cleaned}


def _validate_agent_memory_method(
    raw_method: Any,
    *,
    extra_specs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_method, Mapping):
        raise ValueError("Agent Memory 方案 method 必须是对象")
    forbidden = set(raw_method) & FORBIDDEN_SYSTEM_METHOD_KEYS
    if forbidden:
        raise ValueError(f"方法配置禁止包含部署或运行参数：{', '.join(sorted(forbidden))}")
    if "base_preset" in raw_method or "feature_packs" in raw_method:
        return mp.validate_canonical_method(raw_method, extra_specs=extra_specs)
    return mp.migrate_legacy_method_to_canonical(raw_method)


def compute_system_config_fingerprint(
    subject_id: str,
    cutoff: int,
    cutoffs: list[int],
    method: Mapping[str, Any],
) -> str:
    """Compute a deterministic fingerprint over subject, cutoffs, and pure method config."""
    method_payload = (
        mp.method_fingerprint_payload(method) if subject_id == "agent_memory" else dict(method)
    )
    return canonical_sha256(
        {
            "subject_id": subject_id,
            "cutoff": cutoff,
            "cutoffs": sorted(set(cutoffs)),
            "method": method_payload,
        }
    )


def native_document(profile: Mapping[str, Any], sut: Path | None = None) -> dict[str, Any]:
    """Return or compile the portable native configuration document for ``profile``."""
    if profile.get("subject_id", "agent_memory") != "agent_memory":
        return deepcopy(dict((profile.get("method") or {}).get("system_params") or {}))
    existing_doc = profile.get("native_config")
    method = profile.get("method") or {}
    source_method = profile.get("source_method")
    if isinstance(existing_doc, Mapping) and existing_doc:
        if isinstance(source_method, Mapping):
            return native.with_canvas_changes(existing_doc, source_method, method, sut)
        return deepcopy(dict(existing_doc))
    return native.from_method(method, sut)


def native_method_fingerprint(profile: Mapping[str, Any], sut: Path | None = None) -> str:
    """Compute fingerprint incorporating the native document digest when applicable."""
    if profile.get("subject_id", "agent_memory") != "agent_memory":
        return compute_system_config_fingerprint(
            str(profile["subject_id"]),
            int(profile["cutoff"]),
            list(profile["cutoffs"]),
            profile["method"],
        )
    doc = native_document(profile, sut)
    return canonical_sha256(
        {
            "subject_id": "agent_memory",
            "cutoff": int(profile["cutoff"]),
            "cutoffs": sorted(set(profile["cutoffs"])),
            "access_mode": (profile.get("method") or {}).get("access_mode", "sdk"),
            "native_digest": native.method_digest(doc),
        }
    )


def _resolve_cutoffs(
    payload: Mapping[str, Any],
    existing: Mapping[str, Any] | None,
) -> tuple[int, list[int]]:
    cutoff = validate_int_range(payload.get("cutoff", 50), "cutoff", 1, 200)
    raw_cutoffs = payload.get("cutoffs")
    if raw_cutoffs is None and isinstance(existing, Mapping):
        prev = existing.get("cutoffs")
        if isinstance(prev, list) and len(prev) > 1:
            raw_cutoffs = list(prev)
    if raw_cutoffs is None:
        return cutoff, [cutoff]
    if not isinstance(raw_cutoffs, list) or not raw_cutoffs:
        raise ValueError("cutoffs 必须是非空整数列表")
    cutoffs = sorted({validate_int_range(c, "cutoffs[]", 1, 200) for c in raw_cutoffs} | {cutoff})
    return cutoff, cutoffs


def _resolve_routine_identity(
    payload: Mapping[str, Any],
    existing: Mapping[str, Any] | None,
    subject_id: str,
    pid: str,
) -> tuple[bool, str, str]:
    daily_routine = payload.get("daily_routine", False)
    if not isinstance(daily_routine, bool):
        raise ValueError("daily_routine 必须是布尔值")
    if not daily_routine:
        return False, "", ""
    prefix = f"{subject_id}__"
    stripped = pid[len(prefix) :] if pid.startswith(prefix) and len(pid) > len(prefix) else pid
    fallback_group = normalize_slug(stripped, f"routine_{pid[:8]}")
    ex_group = str((existing or {}).get("routine_config_group") or "").strip()
    ex_tid = str((existing or {}).get("routine_target_id") or "").strip()
    raw_group = str(payload.get("routine_config_group") or ex_group or fallback_group).strip()
    if raw_group.startswith(prefix) and len(raw_group) > len(prefix):
        raw_group = raw_group[len(prefix) :]
    group = normalize_slug(raw_group, fallback_group)
    default_tid = group if group.startswith(prefix) else f"{prefix}{group}"
    raw_tid = str(payload.get("routine_target_id") or ex_tid or default_tid).strip()
    return True, group, normalize_slug(raw_tid, default_tid)


def validate_system_profile(
    payload: Mapping[str, Any],
    *,
    profile_id: str | None = None,
    existing: Mapping[str, Any] | None = None,
    extra_specs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and normalize a SystemProfile payload."""
    if not isinstance(payload, Mapping):
        raise ValueError("记忆方案必须是对象")
    pid = validate_slug_id(
        profile_id or payload.get("id") or f"sp-{uuid4().hex[:10]}",
        "记忆方案 ID",
    )
    name = validate_non_empty_name(payload.get("name"), "记忆方案名称", 160)
    description = str(payload.get("description") or "").strip()[:400]
    subject_id = str(payload.get("subject_id") or "agent_memory").strip()
    if subject_id not in ("agent_memory", "resurface", "mnemotree"):
        raise ValueError("未知的测试对象")
    cutoff, cutoffs = _resolve_cutoffs(payload, existing)
    raw_method = payload.get("method")
    if raw_method is None:
        raise ValueError("缺少 method 配置")
    method = (
        _validate_agent_memory_method(raw_method, extra_specs=extra_specs)
        if subject_id == "agent_memory"
        else _validate_competitor_method(subject_id, raw_method)
    )
    preferred_model = payload.get(
        "preferred_model_profile_id",
        (existing or {}).get("preferred_model_profile_id", ""),
    )
    if preferred_model:
        preferred_model = validate_slug_id(preferred_model, "LLM 组件的模型预设 ID")
    daily_routine, routine_group, routine_tid = _resolve_routine_identity(
        payload, existing, subject_id, pid
    )
    routine_order = payload.get("routine_order", (existing or {}).get("routine_order"))
    valid_order = isinstance(routine_order, int) and not isinstance(routine_order, bool)
    if routine_order is not None and (not valid_order or routine_order < 0):
        raise ValueError("routine_order 必须是非负整数")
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
        "config_fingerprint": compute_system_config_fingerprint(
            subject_id, cutoff, cutoffs, method
        ),
    }


def parse_system_profile_yaml(
    yaml_text: Any,
    *,
    subject: str = "agent_memory",
    access_mode: str = "sdk",
) -> dict[str, Any]:
    """Parse native YAML text into a validated draft SystemProfile."""
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise ValueError("YAML 内容不能为空")
    try:
        doc = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML 解析失败：{exc}") from exc
    if isinstance(doc, dict) and set(doc) == {"memory_api"} and isinstance(doc["memory_api"], dict):
        doc = doc["memory_api"]
    validated_doc = native.validate(doc, subject)
    method = (
        native.canvas_method(validated_doc, access_mode=access_mode)
        if subject == "agent_memory"
        else _validate_competitor_method(subject, {"system_params": validated_doc})
    )
    return {
        "subject_id": subject,
        "cutoff": 50,
        "cutoffs": [50],
        "method": method,
        "native_config": validated_doc,
        "source_method": deepcopy(method),
    }


def _system_profile_from_suite_target(
    target: Mapping[str, Any],
    order: int,
    now: str,
) -> dict[str, Any] | None:
    subject = str(target.get("subject_id") or "")
    if subject not in ("agent_memory", "resurface", "mnemotree"):
        return None
    params = target.get("system_params") or {}
    if subject == "agent_memory":
        method: dict[str, Any] = mp.migrate_legacy_method_to_canonical(
            {
                "engine": params.get("engine", overrides_mod.DEFAULT_ENGINE),
                "access_mode": params.get("access_mode", "sdk"),
                "infer": bool(params.get("infer", True)),
                "classifier": str(params.get("classifier") or "llm"),
                "rewrite": bool(params.get("query_rewrite_enabled", False)),
                "overrides": dict(params.get("overrides") or {}),
            }
        )
    else:
        method = {
            "system_params": {k: params[k] for k in COMPETITOR_FIELDS[subject] if k in params}
        }
    pid = normalize_slug(str(target.get("id") or f"{subject}__{order}"), f"sp_{order}")
    validated = validate_system_profile(
        {
            "id": pid,
            "name": str(target.get("description") or target.get("config_group") or pid)[:160],
            "description": str(target.get("description") or ""),
            "subject_id": subject,
            "cutoff": int(target.get("primary_cutoff") or 50),
            "cutoffs": list(target.get("cutoffs") or [int(target.get("primary_cutoff") or 50)]),
            "method": method,
            "daily_routine": True,
            "routine_config_group": str(target.get("config_group") or ""),
            "routine_target_id": str(target.get("id") or pid),
            "routine_order": order,
        },
        profile_id=pid,
    )
    validated.update(
        {
            "revision": 1,
            "history": [],
            "created_at": now,
            "updated_at": now,
            "created_by": "system",
        }
    )
    return validated


def _seed_from_daily_suite_unlocked(root: Path, kit: Path | None = None) -> None:
    sdir = _system_profiles_dir(root)
    marker = sdir / ".seeded.json"
    if marker.is_file() or (sdir.is_dir() and any(sdir.glob("*.json"))):
        return
    sdir.mkdir(parents=True, exist_ok=True)
    suite_path = locate_daily_suite_path(kit)
    seeded: list[str] = []
    if suite_path.is_file():
        suite_doc = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
        now = now_iso()
        for idx, target in enumerate(suite_doc.get("targets") or []):
            if not target.get("enabled"):
                continue
            record = _system_profile_from_suite_target(target, idx, now)
            if record is not None:
                atomic_write_json(sdir / f"{record['id']}.json", record)
                seeded.append(record["id"])
    atomic_write_json(marker, {"seeded_at": now_iso(), "profiles": seeded})


def _load_native_config_for_record(path: Path, record: Mapping[str, Any], sha: str) -> Any:
    candidates = [
        _native_files_dir(path.parents[1]),
        path.parent / str(record.get("id") or path.stem),
    ]
    for folder in candidates:
        with contextlib.suppress(OSError, ValueError):
            return native.load(folder, sha)
    return None


def _load_profile_record(path: Path) -> dict[str, Any]:
    st = path.stat()
    return deepcopy(_cached_profile_record(str(path.resolve()), st.st_mtime_ns, st.st_size))


@lru_cache(maxsize=256)
def _cached_profile_record(path_str: str, mtime_ns: int, size: int) -> dict[str, Any]:
    """Hydrate one profile JSON; native YAML is content-addressed so (mtime, size) is a safe key."""
    del mtime_ns, size
    path = Path(path_str)
    record = read_json_file(path)
    sha = str(record.get("native_config_sha256") or record.get("native_sha256") or "").strip()
    if sha:
        record.setdefault("native_config_sha256", sha)
        if not record.get("native_config"):
            loaded_doc = _load_native_config_for_record(path, record, sha)
            if isinstance(loaded_doc, dict) and loaded_doc:
                record["native_config"] = loaded_doc
    native_doc = record.get("native_config")
    if not record.get("method") and isinstance(native_doc, Mapping) and native_doc:
        subject = str(record.get("subject_id") or "agent_memory")
        if subject == "agent_memory":
            with contextlib.suppress(ValueError):
                record["method"] = native.canvas_method(
                    native_doc,
                    access_mode=str(record.get("access_mode") or "sdk"),
                )
        else:
            record["method"] = {"system_params": dict(native_doc)}
    if isinstance(record.get("method"), Mapping) and not record.get("source_method"):
        record["source_method"] = deepcopy(dict(record["method"]))
    if "created_at" not in record and record.get("created"):
        record["created_at"] = record["created"]
    if "updated_at" not in record and record.get("updated"):
        record["updated_at"] = record["updated"]
    return record


def list_system_profiles(
    root: Path,
    *,
    kit: Path | None = None,
    subject_id: str | None = None,
    routine_only: bool = False,
) -> list[dict[str, Any]]:
    """List saved SystemProfiles with optional subject and routine filters."""
    with file_lock(Path(root) / ".system-profiles.lock"):
        _seed_from_daily_suite_unlocked(root, kit=kit)
        sdir = _system_profiles_dir(root)
        items: list[dict[str, Any]] = []
        for path in sorted(sdir.glob("*.json")):
            if path.name.startswith("."):
                continue
            try:
                rec = _load_profile_record(path)
            except (OSError, ValueError):
                continue
            if subject_id and rec.get("subject_id") != subject_id:
                continue
            if routine_only and not rec.get("daily_routine"):
                continue
            items.append(rec)
    items.sort(
        key=lambda r: (
            0 if r.get("daily_routine") else 1,
            r.get("routine_order") if isinstance(r.get("routine_order"), int) else 9999,
            str(r.get("updated_at") or ""),
        )
    )
    return items


def get_system_profile(
    root: Path,
    profile_id: str,
    *,
    kit: Path | None = None,
) -> dict[str, Any]:
    """Fetch a single SystemProfile by ID."""
    pid = validate_slug_id(profile_id, "记忆方案 ID")
    with file_lock(Path(root) / ".system-profiles.lock"):
        _seed_from_daily_suite_unlocked(root, kit=kit)
        target = _system_profiles_dir(root) / f"{pid}.json"
        if not target.is_file():
            raise FileNotFoundError(f"未找到记忆方案 {pid}")
        return _load_profile_record(target)


def save_system_profile(
    root: Path,
    payload: Mapping[str, Any],
    options: SystemProfileSaveOptions | None = None,
) -> dict[str, Any]:
    """Validate, version, and persist a SystemProfile + content-addressed native YAML."""
    opts = options or SystemProfileSaveOptions()
    with file_lock(Path(root) / ".system-profiles.lock"):
        _seed_from_daily_suite_unlocked(root, kit=opts.kit)
        sdir = _system_profiles_dir(root)
        existing: dict[str, Any] | None = None
        if opts.profile_id:
            target = sdir / f"{validate_slug_id(opts.profile_id, '记忆方案 ID')}.json"
            if target.is_file():
                existing = _load_profile_record(target)
        validated = validate_system_profile(
            payload,
            profile_id=opts.profile_id,
            existing=existing,
            extra_specs=opts.extra_specs,
        )
        doc_source = {
            **validated,
            "native_config": payload.get("native_config") or (existing or {}).get("native_config"),
            "source_method": payload.get("source_method") or (existing or {}).get("source_method"),
        }
        doc = native.validate(native_document(doc_source, opts.sut), validated["subject_id"])
        sha = native.store(_native_files_dir(root), doc)
        validated["native_config"] = doc
        validated["native_config_sha256"] = sha
        validated["source_method"] = deepcopy(validated["method"])
        validated["config_fingerprint"] = native_method_fingerprint(validated, opts.sut)
        now = now_iso()
        history = list((existing or {}).get("history") or [])
        if existing is not None:
            history.insert(
                0,
                {
                    "revision": int(existing.get("revision") or 1),
                    "updated_at": existing.get("updated_at", now),
                    "config_fingerprint": existing.get("config_fingerprint", ""),
                },
            )
            history = history[:MAX_PROFILE_HISTORY]
        record = {
            **validated,
            "revision": (int(existing.get("revision") or 1) + 1) if existing else 1,
            "history": history,
            "created_at": existing.get("created_at", now) if existing else now,
            "updated_at": now,
            "created_by": existing.get("created_by", opts.created_by)
            if existing
            else opts.created_by,
        }
        atomic_write_json(sdir / f"{record['id']}.json", record)
    return record


def delete_system_profile(
    root: Path,
    profile_id: str,
    *,
    kit: Path | None = None,
) -> dict[str, Any]:
    """Delete a saved SystemProfile by ID."""
    pid = validate_slug_id(profile_id, "记忆方案 ID")
    with file_lock(Path(root) / ".system-profiles.lock"):
        _seed_from_daily_suite_unlocked(root, kit=kit)
        target = _system_profiles_dir(root) / f"{pid}.json"
        if not target.is_file():
            raise FileNotFoundError(f"未找到记忆方案 {pid}")
        target.unlink()
    return {"deleted": True, "id": pid}


def diff_system_profiles(
    root: Path,
    id_a: str,
    id_b: str,
    *,
    kit: Path | None = None,
) -> dict[str, Any]:
    """Compute a structured YAML diff between two SystemProfiles."""
    prof_a = get_system_profile(root, id_a, kit=kit)
    prof_b = get_system_profile(root, id_b, kit=kit)
    return assembly.diff_profiles(prof_a, prof_b, native_document(prof_a), native_document(prof_b))


def preview_1d_sweep(
    system_profile: Mapping[str, Any],
    param_key: str,
    values: Any,
    *,
    max_variants: int = 8,
) -> list[dict[str, Any]]:
    """Expand a 1D scalar/enum parameter sweep into validated variant profiles."""
    return assembly.build_sweep_variants(
        system_profile,
        param_key,
        values,
        (validate_system_profile, native_document, native_method_fingerprint),
        max_variants=max_variants,
    )


def assemble_task_config(
    system_profile: Mapping[str, Any],
    model_profile: Mapping[str, Any],
    sample: Any,
    options: assembly.TaskAssemblyOptions | None = None,
) -> dict[str, Any]:
    """Assemble an executable task configuration from orthogonal 4D inputs."""
    return assembly.assemble_task_config(
        system_profile,
        model_profile,
        sample,
        native_document(system_profile),
        options,
    )


profile_metadata_for_target = assembly.profile_metadata_for_target
TaskAssemblyOptions = assembly.TaskAssemblyOptions
