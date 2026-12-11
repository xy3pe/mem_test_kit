"""History-build timing store and subject/config metadata assembly for canonical runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.metrics.latency_stats import is_finite_number
from mem_eval_workbench.reporting.formatters import as_dict
from mem_eval_workbench.reporting.report_io import (
    is_jiuwen_sut_name,
    iter_jsonl,
    load_master_native_identity,
    safe_read_json,
)

_NATIVE_SUT_DISPLAY_NAMES: dict[str, str] = {
    "resurface": "Resurface",
    "mnemotree": "mnemotree",
    "starwing": "Starwing",
    "mem0": "Mem0",
    "zep": "Zep",
}


@dataclass
class HistoryTimingStore:
    """Mutable store tracking highest-priority history-build timings per history_id."""

    build_seconds: dict[str, float] = field(default_factory=dict)
    status: dict[str, str] = field(default_factory=dict)
    turn_ack_ms: dict[str, list[float]] = field(default_factory=dict)
    turn_ready_ms: dict[str, list[float]] = field(default_factory=dict)
    deferred_ms: dict[str, float] = field(default_factory=dict)
    has_queued: dict[str, bool] = field(default_factory=dict)
    reused: dict[str, bool] = field(default_factory=dict)
    priority: dict[str, int] = field(default_factory=dict)


def _extract_turn_timings(am_doc: Mapping[str, Any]) -> tuple[list[float], list[float], bool]:
    ack_ms: list[float] = []
    ready_ms: list[float] = []
    has_queued = False
    raw_turns = am_doc.get("turns")
    if isinstance(raw_turns, list):
        for item in raw_turns:
            if not isinstance(item, Mapping):
                continue
            if is_finite_number(item.get("wall_ms")):
                ack_ms.append(float(item["wall_ms"]))
            if is_finite_number(item.get("completed_wall_ms")):
                ready_ms.append(float(item["completed_wall_ms"]))
            if str(item.get("state") or "").strip().lower() in {
                "queued",
                "pending",
                "accepted",
                "async",
            }:
                has_queued = True
    return ack_ms, ready_ms, has_queued


def record_history_build_job(
    store: HistoryTimingStore,
    hid: str,
    status: str,
    folder: Path,
    dt_pair: tuple[datetime | None, datetime | None],
) -> dict[str, Any]:
    """Ingest one history-build worker directory into ``store`` and return ``add_metrics``."""
    am_doc = as_dict(safe_read_json(folder / "add_metrics.json"))
    reused = str(am_doc.get("status") or "").strip().lower() == "reused"
    wall_sec = (
        float(am_doc["wall_ms"]) / 1000.0 if is_finite_number(am_doc.get("wall_ms")) else None
    )
    ack_ms, ready_ms, has_queued = _extract_turn_timings(am_doc)
    deferred = (
        float(am_doc["deferred_build_wall_ms"])
        if is_finite_number(am_doc.get("deferred_build_wall_ms"))
        and float(am_doc["deferred_build_wall_ms"]) > 0
        else None
    )
    if not reused and not ack_ms and (folder / "history-events.jsonl").is_file():
        ev_ms = [
            float(it["wall_ms"])
            for it in iter_jsonl(folder / "history-events.jsonl")
            if it.get("state") == "written" and is_finite_number(it.get("wall_ms"))
        ]
        if ev_ms:
            ack_ms.extend(ev_ms)
            wall_sec = wall_sec if wall_sec is not None else sum(ev_ms) / 1000.0
    claimed_dt, ended_dt = dt_pair
    has_wall_window = claimed_dt is not None and ended_dt is not None
    if not reused and wall_sec is None and has_wall_window:
        wall_sec = max(0.0, (ended_dt - claimed_dt).total_seconds())

    cand_prio = 3 if (status == "succeeded" and not reused) else (2 if status == "succeeded" else 1)
    if cand_prio >= store.priority.get(hid, 0):
        store.priority[hid] = cand_prio
        store.status[hid] = status
        store.reused[hid] = reused
        if reused:
            for mapping in (
                store.build_seconds,
                store.turn_ack_ms,
                store.turn_ready_ms,
                store.deferred_ms,
            ):
                mapping.pop(hid, None)
            store.has_queued[hid] = False
        else:
            if wall_sec is not None:
                store.build_seconds[hid] = wall_sec
            else:
                store.build_seconds.pop(hid, None)
            store.turn_ack_ms[hid] = ack_ms
            store.turn_ready_ms[hid] = ready_ms
            if deferred is not None:
                store.deferred_ms[hid] = deferred
            else:
                store.deferred_ms.pop(hid, None)
            store.has_queued[hid] = has_queued
    return dict(am_doc)


def collect_mcp_calls(attempts: Sequence[Path]) -> dict[str, Any]:
    """Summarize MCP Streamable HTTP tool calls from canonical worker audit logs."""
    tools: set[str] = set()
    succeeded: dict[str, int] = {}
    for attempt_root in attempts:
        for audit in (attempt_root / "canonical-worker").glob("*/*/mcp-calls.jsonl"):
            for row in iter_jsonl(audit):
                if row.get("method") == "initialize":
                    tools.update(row.get("tools", []))
                elif row.get("success") is True:
                    name = str(row["method"])
                    succeeded[name] = succeeded.get(name, 0) + 1
    return {"available_tools": len(tools), "succeeded": dict(sorted(succeeded.items()))}


def assemble_agent_meta(
    root: Path,
    attempts: Sequence[Path],
    spec: Mapping[str, Any],
    observed: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Assemble ``subject`` and ``config_group`` metadata for canonical/native runs."""
    identity = as_dict(safe_read_json(root / "mini8-run.json", {}))
    native_id = load_master_native_identity(root)
    cache_dep = as_dict(safe_read_json(root / "cache-deployment.json", {}))
    sel_doc = as_dict(safe_read_json(root / "artifacts" / "canonical" / "selection.json", {}))
    spec_subject, spec_cg = as_dict(spec.get("subject")), as_dict(spec.get("config_group"))
    rel_id = as_dict(native_id.get("release_identity"))
    mm = as_dict(native_id.get("method_manifest"))
    mm_mem = as_dict(mm.get("memory"))
    mm_params = as_dict(as_dict(mm.get("protocol")).get("parameters"))
    sut_spec = observed["sut_spec"] or as_dict(mm_params.get("memory_sut"))
    arms: list[str] = observed["arms"]
    inferred_arm = next((a for a in arms if a != "baseline"), arms[0] if arms else "")
    inferred_kind = str(
        sut_spec.get("kind") or mm_mem.get("memory_id") or inferred_arm or ""
    ).strip()
    is_native_comp = bool(
        not spec_subject and inferred_kind and not is_jiuwen_sut_name(inferred_kind)
    )
    if is_native_comp:
        slug = inferred_kind.lower()
        subject_meta: dict[str, Any] = {
            "subject_id": slug,
            "subject_name": _NATIVE_SUT_DISPLAY_NAMES.get(slug)
            or str(sut_spec.get("name") or inferred_kind),
            "subject_type": "competitor",
            "repository": str(sut_spec.get("repository") or ""),
            "commit": str(
                sut_spec.get("commit")
                or mm_mem.get("version")
                or rel_id.get("sut_commit_sha")
                or ""
            ),
            "kit_commit": str(rel_id.get("kit_commit_sha") or ""),
        }
    else:
        subject_meta = {
            "subject_id": spec_subject.get("subject_id", "agent_memory"),
            "subject_name": spec_subject.get("subject_name", "Agent Memory"),
            "subject_type": spec_subject.get("subject_type", "agent_memory"),
            "repository": spec_subject.get(
                "repository", "https://gitcode.com/openJiuwen/agent-memory.git"
            ),
            "commit": spec_subject.get("commit")
            or spec.get("sut")
            or rel_id.get("sut_commit_sha")
            or mm_mem.get("version")
            or "",
            "kit_commit": spec_subject.get("kit_commit")
            or spec.get("kit")
            or rel_id.get("kit_commit_sha")
            or "",
        }
        for key in (
            "sut_repo",
            "ref",
            "sut_branch",
            "sut_mr",
            "is_custom_branch",
            "is_official_main",
        ):
            if key in spec_subject and spec_subject[key] not in (None, ""):
                subject_meta[key] = spec_subject[key]
    if spec_cg:
        cg_meta = dict(spec_cg)
        if subject_meta["subject_type"] == "agent_memory":
            mode = as_dict(spec_cg.get("system_params")).get("access_mode", "sdk")
            subject_meta["access_mode"] = mode
            if mode == "mcp":
                subject_meta["mcp_calls"] = collect_mcp_calls(attempts)
    else:
        cg_name = (
            spec.get("feature_arm")
            or inferred_arm
            or (f"{subject_meta['subject_id']}_native" if is_native_comp else "baseline")
        )
        cg_meta = {
            "name": cg_name,
            "description": "",
            "method_fingerprint": identity.get("method_fingerprint")
            or sel_doc.get("method_fingerprint")
            or native_id.get("method_fingerprint")
            or spec.get("method")
            or "",
            "deployment_id": identity.get("deployment_id")
            or sel_doc.get("deployment_id")
            or native_id.get("runtime_deployment_id")
            or "",
            "cutoffs": list(observed["cutoffs"]),
            "primary_cutoff": observed["primary_cutoff"],
            "workers": spec.get("workers"),
            "llm": {
                "model": cache_dep.get("model", ""),
                "endpoint": cache_dep.get("endpoint", ""),
                "max_tokens": cache_dep.get("max_tokens"),
                "thinking_enabled": cache_dep.get("thinking") != "disabled",
            },
            "embedding": {
                "model": "bge-m3:567m",
                "dimensions": 1024,
                "digest": cache_dep.get("embedding_digest", ""),
            },
            "system_params": {
                "infer": spec.get("infer", True),
                "classifier": spec.get("classifier", "llm"),
                "feature_arm": cg_name,
            },
            "cache_policy": {
                "llm_cache_mode": "read-write",
                "embedding_cache_mode": "read-write",
                "cache_dir": cache_dep.get("cache_dir", ""),
            },
        }
    return subject_meta, cg_meta
