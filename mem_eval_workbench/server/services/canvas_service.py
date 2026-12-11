"""Canonical method profile catalog, resolution, and SUT static schema inspection service."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_eval.engine import method_profile as mp
from mem_eval.engine import sut_schema
from mem_eval_workbench.server.middleware import bytes_etag


def _stat_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


@lru_cache(maxsize=8)
def _cached_canonical_catalog(
    sut_str: str,
    schema_sig: tuple[int, int],
    features_sig: tuple[int, int],
    sdk_sig: tuple[int, int],
    inventory_sig: tuple[int, int],
) -> tuple[bytes, str]:
    del schema_sig, features_sig, sdk_sig, inventory_sig
    loaded_schema = sut_schema.load_sut_schema(Path(sut_str))
    payload = mp.catalog(extra_schema=loaded_schema)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return data, bytes_etag(data)


def get_cached_canonical_catalog(sut: Path, kit_root: Path) -> tuple[bytes, str]:
    """Return cached canonical catalog UTF-8 JSON bytes and ETag."""
    sut_path = Path(sut).resolve()
    profiles_dir = Path(kit_root) / "configs" / "profiles"
    return _cached_canonical_catalog(
        str(sut_path),
        _stat_sig(sut_path / "config_schema.json"),
        _stat_sig(profiles_dir / "console_canvas_features.yml"),
        _stat_sig(profiles_dir / "console_sdk_profile.yml"),
        _stat_sig(profiles_dir / "console_feature_inventory.yml"),
    )


def load_sut_schema(sut: Path) -> dict[str, Any]:
    """Load declarative SUT schema without importing SUT code."""
    return sut_schema.load_sut_schema(Path(sut))


def source_parameter_reads(sut: Path, revision: str) -> dict[str, Any]:
    """Return AST-indexed parameter reads from the SUT source tree."""
    return sut_schema.source_parameter_reads(Path(sut), revision)


def _parse_cutoffs(body: Mapping[str, Any]) -> tuple[int, list[int]]:
    raw_cutoff = body.get("cutoff", 50)
    cutoff_val = int(raw_cutoff) if str(raw_cutoff).isdigit() else 50
    raw_cutoffs = body.get("cutoffs")
    if isinstance(raw_cutoffs, list) and raw_cutoffs:
        parsed = {int(c) for c in raw_cutoffs if str(c).isdigit()} | {cutoff_val}
        return cutoff_val, sorted(parsed)
    return cutoff_val, [cutoff_val]


def attach_system_fingerprint(
    resolved: dict[str, Any],
    body: Mapping[str, Any],
    compute_fp: Any,
) -> dict[str, Any]:
    """Attach ``system_config_fingerprint`` onto a resolved canonical payload."""
    try:
        cutoff_val, cutoffs_val = _parse_cutoffs(body)
        resolved["system_config_fingerprint"] = compute_fp(
            "agent_memory",
            cutoff_val,
            cutoffs_val,
            resolved["canonical"],
        )
    except (ValueError, TypeError, KeyError):
        pass
    return resolved


def resolve_canonical_payload(
    sut: Path,
    body: Mapping[str, Any],
    compute_fp: Any,
) -> dict[str, Any]:
    """Resolve canonical method configuration (supporting optional legacy_method)."""
    loaded_schema = sut_schema.load_sut_schema(Path(sut))
    method: Mapping[str, Any] = body
    if "legacy_method" in body and body["legacy_method"] is not None:
        if not isinstance(body["legacy_method"], Mapping):
            raise ValueError("历史方案的方法配置必须是对象")
        method = mp.migrate_legacy_method_to_canonical(body["legacy_method"])
    resolved = mp.resolve_canonical_method(method, extra_specs=loaded_schema.get("parameters"))
    return attach_system_fingerprint(resolved, body, compute_fp)


def resolve_from_yaml(
    sut: Path,
    body: Mapping[str, Any],
    compute_fp: Any,
) -> dict[str, Any]:
    """Import canonical method profile from full YAML text."""
    loaded_schema = sut_schema.load_sut_schema(Path(sut))
    resolved = mp.canonical_from_full_yaml(
        str(body.get("yaml") or ""),
        base_preset=str(body.get("base_preset") or "baseline_top50"),
        engine=str(body.get("engine") or "in_memory"),
        access_mode=str(body.get("access_mode") or "sdk"),
        extra_specs=loaded_schema.get("parameters"),
    )
    return attach_system_fingerprint(resolved, body, compute_fp)


def resolve_from_sdk(
    sut: Path,
    body: Mapping[str, Any],
    compute_fp: Any,
) -> dict[str, Any]:
    """Import canonical method profile from an SDK profile object."""
    loaded_schema = sut_schema.load_sut_schema(Path(sut))
    sdk_obj = body.get("sdk_profile")
    current = body.get("current_method")
    opts = mp.SdkImportOptions(
        base_preset=str(body.get("base_preset") or "baseline_top50"),
        engine=str(body.get("engine") or "in_memory"),
        access_mode=str(body.get("access_mode") or "sdk"),
        current_method=current if isinstance(current, Mapping) else None,
        extra_specs=loaded_schema.get("parameters"),
    )
    resolved = mp.canonical_from_sdk_profile(
        sdk_obj if isinstance(sdk_obj, Mapping) else {},
        options=opts,
    )
    return attach_system_fingerprint(resolved, body, compute_fp)
