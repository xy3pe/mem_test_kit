"""ContextVar-backed telemetry attribution scope for cache and model-call events."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from mem_eval.model_access.common_call import (
    append_audit,
    audit_path,
    current_model_call_context,
)

_TELEMETRY_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar(
    "mini8_telemetry_scope", default=None
)


@contextmanager
def telemetry_scope(
    *,
    phase: str | None = None,
    source_id: str | None = None,
    history_id: str | None = None,
    query_id: str | None = None,
    top_k: int | None = None,
) -> Iterator[None]:
    """Attach structured stage/question/cutoff attribution to ``cache-events.jsonl``."""
    merged = dict(_TELEMETRY_SCOPE.get() or {})
    updates = {
        "phase": phase,
        "source_id": source_id,
        "history_id": history_id,
        "query_id": query_id,
        "top_k": top_k,
    }
    for key, value in updates.items():
        if value is not None:
            merged[key] = value
    token = _TELEMETRY_SCOPE.set(merged)
    try:
        yield
    finally:
        _TELEMETRY_SCOPE.reset(token)


def current_telemetry_scope() -> dict[str, Any]:
    """Return a shallow copy of the active telemetry attribution scope."""
    return dict(_TELEMETRY_SCOPE.get() or {})


def infer_phase(stage: str, scope: Mapping[str, Any]) -> str:
    """Infer canonical evaluation phase from stage name and active telemetry scope."""
    explicit = scope.get("phase")
    if stage in {"answer", "judge"}:
        return stage
    if stage == "query_rewrite":
        return "retrieval"
    if stage in {"extract", "dedup.single", "dedup.batch", "merge"}:
        return "history_build"
    if explicit:
        return str(explicit)
    return "history_build"


def attach_scope_fields(row: dict[str, Any], stage: str) -> None:
    """Populate phase, source, history, query, and cutoff fields onto a telemetry event row."""
    scope = current_telemetry_scope()
    model_ctx = current_model_call_context()
    row["phase"] = infer_phase(stage, scope)
    if scope.get("source_id"):
        row["source_id"] = scope["source_id"]
    elif model_ctx.metadata.get("source_id"):
        row["source_id"] = model_ctx.metadata["source_id"]
    if scope.get("history_id"):
        row["history_id"] = scope["history_id"]
    elif model_ctx.metadata.get("history_id"):
        row["history_id"] = model_ctx.metadata["history_id"]
    if scope.get("query_id"):
        row["query_id"] = scope["query_id"]
    elif model_ctx.query_id:
        row["query_id"] = model_ctx.query_id
    if scope.get("top_k") is not None:
        row["top_k"] = int(scope["top_k"])


def record_cache_metric(row: Mapping[str, Any], *, target_path: Path | None = None) -> None:
    """Append one cache/transport telemetry row to ``target_path`` or the active audit dir."""
    if target_path is not None:
        append_audit(dict(row), target_path)
        return
    path = audit_path()
    if path:
        append_audit(dict(row), path.with_name("cache-events.jsonl"))


__all__ = [
    "attach_scope_fields",
    "current_telemetry_scope",
    "infer_phase",
    "record_cache_metric",
    "telemetry_scope",
]
