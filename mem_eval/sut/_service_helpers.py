"""Pure helper functions for ``NativeSUTBackend`` status, evidence, and observation records."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from mem_eval.common.contracts.specs import canonical_sha256
from mem_eval.common.contracts.sut import (
    BuildState,
    EvidenceItem,
    ProvenanceStatus,
    StoreStatus,
    SUTScope,
)


def build_observation_row(
    *,
    kind: str,
    scope: SUTScope,
    operation_ctx: Any,
    fields: Mapping[str, Any],
) -> dict[str, Any]:
    """Build one persisted ``SUTJournal`` observation row."""
    return {
        "observation_id": uuid.uuid4().hex,
        "sequence": 0,
        "observed_at": datetime.now(UTC).isoformat(),
        "run_id": scope.run_id,
        "sut_kind": kind,
        "history_id": scope.history_id,
        "store_id": scope.store_id,
        "store_attempt": scope.store_attempt,
        "stage_execution_id": operation_ctx.operation_id,
        "operation_id": operation_ctx.operation_id,
        "task_id": operation_ctx.operation_id,
        "parent_task_id": None,
        "span_id": uuid.uuid4().hex,
        "parent_span_id": operation_ctx.operation_id,
        "query_id": operation_ctx.query_id,
        "retrieval_execution_id": (
            operation_ctx.operation_id if operation_ctx.phase == "retrieval" else None
        ),
        "trigger_phase": operation_ctx.phase,
        "work_kind": fields["work_kind"],
        "state": fields["state"],
        "duration_ms": fields["duration_ms"],
        "clock_domain": "service-perf-counter",
        "usage_status": fields["usage_status"],
        "usage": dict(fields["usage"]),
        "metadata": dict(fields["metadata"]),
    }


def build_store_status(
    *,
    store_id: str,
    identity: Mapping[str, Any],
    row: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    watermark: int,
) -> StoreStatus:
    """Compute canonical ``StoreStatus`` from journal store row and receipts."""
    uncertain = sum(item["state"] == "running" for item in receipts)
    failed = sum(item["state"] == "failed" for item in receipts)
    if uncertain:
        state = BuildState.UNCERTAIN
    elif row["state"] == "deleted":
        state = BuildState.FAILED
    else:
        state = BuildState(row["state"])
    manifest = (
        canonical_sha256(
            {
                "identity": dict(identity),
                "scope": json.loads(row["scope"]),
                "receipts": list(receipts),
            }
        )
        if row["closed"]
        else None
    )
    return StoreStatus(
        store_id,
        bool(row["closed"]),
        len(receipts),
        sum(item["state"] == "completed" for item in receipts),
        0,
        0,
        failed + uncertain,
        state,
        "native-eager-operations-and-explicit-lazy-index-barrier",
        state is BuildState.DEGRADED,
        not uncertain and state in {BuildState.COMPLETED, BuildState.DEGRADED},
        watermark,
        manifest,
    )


def build_evidence_items(
    sources: Mapping[str, tuple[str, str]],
    rows: Sequence[Mapping[str, Any]],
) -> list[EvidenceItem]:
    """Map native search hits to ``EvidenceItem`` records with verified provenance."""
    items: list[EvidenceItem] = []
    for row in rows:
        ids = row.get("source_ids", [])
        supported = bool(ids) and all(value in sources for value in ids)
        events = tuple(dict.fromkeys(sources[value][0] for value in ids if value in sources))
        sessions = tuple(dict.fromkeys(sources[value][1] for value in ids if value in sources))
        items.append(
            EvidenceItem(
                str(row["id"]),
                row["content"],
                row.get("score"),
                events if supported else (),
                sessions if supported else (),
                ProvenanceStatus.SUPPORTED if supported else ProvenanceStatus.UNAVAILABLE,
            )
        )
    return items


def mark_resurface_degradation(
    attempts: Sequence[Mapping[str, Any]],
    native: dict[str, Any],
) -> None:
    """Mark a Resurface search response degraded if any logical embedding request failed."""
    logical: dict[str, str] = {}
    for row in attempts:
        if row["work_kind"] == "embedding":
            req_id = row["metadata"].get("logical_request_id", row["observation_id"])
            logical[req_id] = row["state"]
    if any(value == "failed" for value in logical.values()):
        native["degraded"] = True
        native["degraded_reason"] = "native_dense_provider_path_failed"


__all__ = [
    "build_evidence_items",
    "build_observation_row",
    "build_store_status",
    "mark_resurface_degradation",
]
