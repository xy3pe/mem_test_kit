"""Validation of profile methods, cutoffs and scheduled target identities."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mem_eval.engine import method_profile as mp
from mem_eval_workbench.server.services.profile_store import (
    COMPETITOR_FIELDS,
    FORBIDDEN_SYSTEM_METHOD_KEYS,
    normalize_slug,
    validate_int_range,
)


def validate_competitor_method(subject_id: str, raw_method: Any) -> dict[str, Any]:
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


def validate_agent_memory_method(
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


def resolve_cutoffs(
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


def resolve_routine_identity(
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
