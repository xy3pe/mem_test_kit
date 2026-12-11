"""Artifact IO and staging projection helpers for QA replay source preparation."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.benchmark import QueryCase
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher.manifest import retrieval_snapshot_path
from mem_eval.sut.observer import snapshot_value

LEGACY_SOURCE_SCHEMA_VERSION = 1
QA_REPLAY_SOURCE_SCHEMA_VERSION = 2
REPLAY_SOURCE_REPORT_SCHEMA = QA_REPLAY_SOURCE_SCHEMA_VERSION


class QASourceMigrationError(RuntimeError):
    """A legacy run cannot be projected into a lossless QA replay source."""


@dataclass(frozen=True)
class QASourceMigrationSummary:
    """Summary returned by ``prepare_qa_replay_source``."""

    source_result: str
    output: str
    query_count: int
    history_count: int
    source_query_counts: Mapping[str, int]
    query_manifest_sha256: str
    dry_run: bool


@dataclass(frozen=True)
class LegacyArtifacts:
    """Validated legacy v1 canonical artifacts loaded from a completed source run."""

    report: Mapping[str, Any]
    report_sha256: str
    histories: Mapping[str, tuple[Path, Mapping[str, Any]]]
    queries: Mapping[str, tuple[Path, Mapping[str, Any]]]
    executions: Mapping[str, tuple[Path, Mapping[str, Any]]]
    query_results: Mapping[str, tuple[Path, Mapping[str, Any]]]


@dataclass(frozen=True)
class QueryProjectionContext:
    """Inputs required to project one query and its retrieval snapshot into staging."""

    source_root: Path
    staging_root: Path
    artifacts: LegacyArtifacts
    units_by_history: Mapping[str, Mapping[str, str]]
    required_top_k: int


def read_json_artifact(path: Path) -> Mapping[str, Any]:
    """Read a JSON object artifact or raise ``QASourceMigrationError``."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QASourceMigrationError(f"cannot read JSON artifact: {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise QASourceMigrationError(f"expected JSON object: {path}")
    return payload


def write_snapshot_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write a canonical snapshot JSON file with sorted keys and trailing newline."""
    atomic_write_json(path, snapshot_value(payload), indent=2, sort_keys=True)


def require_legacy_schema(payload: Mapping[str, Any], path: Path) -> None:
    """Ensure a source artifact carries ``LEGACY_SOURCE_SCHEMA_VERSION``."""
    if payload.get("schema_version") != LEGACY_SOURCE_SCHEMA_VERSION:
        raise QASourceMigrationError(
            f"source artifact schema must be v{LEGACY_SOURCE_SCHEMA_VERSION}: {path}"
        )


def _load_legacy_histories(source: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    histories: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((source / "artifacts/canonical/history-builds").glob("*.json")):
        payload = read_json_artifact(path)
        require_legacy_schema(payload, path)
        history_id = str(payload.get("history_id", "")).strip()
        if not history_id or history_id in histories:
            raise QASourceMigrationError(
                f"history artifact id is missing or duplicated: {history_id!r}"
            )
        histories[history_id] = (path, payload)
    return histories


def _load_legacy_queries(source: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    queries: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((source / "artifacts/canonical/queries").glob("*.json")):
        payload = read_json_artifact(path)
        require_legacy_schema(payload, path)
        raw_query = payload.get("query")
        if not isinstance(raw_query, Mapping):
            raise QASourceMigrationError(f"query artifact has no query object: {path}")
        query_id = str(raw_query.get("query_id", "")).strip()
        if not query_id or query_id in queries:
            raise QASourceMigrationError(
                f"query artifact id is missing or duplicated: {query_id!r}"
            )
        queries[query_id] = (path, payload)
    return queries


def _load_legacy_executions(source: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    executions: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    worker_dir = source / "canonical-worker/query_eval"
    for path in sorted(worker_dir.glob("*/query_execution.json")):
        payload = read_json_artifact(path)
        require_legacy_schema(payload, path)
        query_id = str(payload.get("query_id", "")).strip()
        if not query_id or query_id in executions:
            raise QASourceMigrationError(
                f"query execution id is missing or duplicated: {query_id!r}"
            )
        executions[query_id] = (path, payload)
    return executions


def _load_legacy_query_results(source: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    query_results: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((source / "artifacts/canonical/query-results").glob("*.json")):
        payload = read_json_artifact(path)
        require_legacy_schema(payload, path)
        evaluation = payload.get("evaluation")
        if not isinstance(evaluation, Mapping):
            raise QASourceMigrationError(f"query result has no evaluation object: {path}")
        query_id = str(evaluation.get("query_id", "")).strip()
        if not query_id or query_id in query_results:
            raise QASourceMigrationError(f"query result id is missing or duplicated: {query_id!r}")
        query_results[query_id] = (path, payload)
    return query_results


def load_legacy_artifacts(source: Path) -> LegacyArtifacts:
    """Load and cross-check all legacy v1 artifacts from a completed source run."""
    complete = source / "EXPERIMENT_COMPLETE"
    if not complete.is_file():
        raise QASourceMigrationError(f"source run is not complete: {complete}")
    report_path = source / "report.json"
    report = read_json_artifact(report_path)
    if report.get("report_kind") != "canonical_memory_evaluation":
        raise QASourceMigrationError("source report kind is not canonical_memory_evaluation")
    query_count = int(report.get("query_count", 0))
    if query_count <= 0:
        raise QASourceMigrationError("source report query_count must be positive")
    if report.get("status_counts") != {"succeeded": query_count}:
        raise QASourceMigrationError(
            f"source report is not fully successful: {report.get('status_counts')!r}"
        )

    histories = _load_legacy_histories(source)
    queries = _load_legacy_queries(source)
    executions = _load_legacy_executions(source)
    query_results = _load_legacy_query_results(source)

    expected = set(queries)
    if query_count != len(queries):
        raise QASourceMigrationError(
            f"report query_count {query_count} differs from query artifacts {len(queries)}"
        )
    for name, artifacts in (("query execution", executions), ("query result", query_results)):
        if set(artifacts) != expected:
            missing = sorted(expected - set(artifacts))
            extra = sorted(set(artifacts) - expected)
            raise QASourceMigrationError(
                f"{name} artifacts differ from queries: missing={missing[:5]} extra={extra[:5]}"
            )
    return LegacyArtifacts(
        report=report,
        report_sha256=sha256_file(report_path),
        histories=histories,
        queries=queries,
        executions=executions,
        query_results=query_results,
    )


def _inverse_key2ids(history_payload: Mapping[str, Any]) -> dict[str, list[str]]:
    inverse: dict[str, list[str]] = {}
    for event_id, unit_ids in history_payload.get("key2ids", {}).items():
        for unit_id in unit_ids:
            inverse.setdefault(str(unit_id), []).append(str(event_id))
    return inverse


def _project_single_query(
    ctx: QueryProjectionContext,
    source_id: str,
    query_id: str,
    current_query: QueryCase,
) -> None:
    old_path, old_payload = ctx.artifacts.queries[query_id]
    projected_query = {
        "schema_version": QA_REPLAY_SOURCE_SCHEMA_VERSION,
        "source_id": source_id,
        "history_id": current_query.history_id,
        "context_profile_id": str(old_payload.get("context_profile_id", "")),
        "query": snapshot_value(current_query),
        "migration": {
            "kind": "legacy-query-evaluation-v1",
            "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
            "source_sha256": sha256_file(old_path),
            "legacy_gold_present": "gold" in old_payload.get("query", {}),
        },
    }
    write_snapshot_json(
        ctx.staging_root / "artifacts/canonical/queries" / old_path.name,
        projected_query,
    )

    old_exec_path, old_exec = ctx.artifacts.executions[query_id]
    _, history_payload = ctx.artifacts.histories[current_query.history_id]
    units = ctx.units_by_history[current_query.history_id]
    ranked_unit_ids = [str(val) for val in old_exec.get("ranked_unit_ids", ())][
        : ctx.required_top_k
    ]
    inverse = _inverse_key2ids(history_payload)
    sessions = old_exec.get("context_session_ids")
    if not isinstance(sessions, list):
        raise QASourceMigrationError(
            f"legacy query execution sessions are invalid: {old_exec_path}"
        )
    artifact_rel = retrieval_snapshot_path(query_id, ctx.required_top_k)
    retrieval_payload = {
        "schema_version": 1,
        "query_id": query_id,
        "history_id": current_query.history_id,
        "status": "succeeded",
        "requested_top_n": ctx.required_top_k,
        "returned_count": len(ranked_unit_ids),
        "public_wall_ms": float(old_exec.get("memory_retrieval_e2e_wall_ms", 0.0)),
        "storage_recall_wall_ms": float(old_exec.get("storage_recall_wall_ms", 0.0)),
        "ranked_unit_ids": ranked_unit_ids,
        "ranked_items": [],
        "contents": [units[unit_id] for unit_id in ranked_unit_ids],
        "events_by_item": [inverse.get(unit_id, []) for unit_id in ranked_unit_ids],
        "context_session_ids": sessions[: ctx.required_top_k],
        "native_result": {},
    }
    artifact_abs = ctx.staging_root / "artifacts" / artifact_rel
    write_snapshot_json(artifact_abs, retrieval_payload)
    projected_execution = {
        "schema_version": 4,
        "query_id": query_id,
        "history_id": current_query.history_id,
        "cutoffs": {
            str(ctx.required_top_k): {
                "retrieval": {
                    "status": "succeeded",
                    "requested_top_n": ctx.required_top_k,
                    "artifact_path": artifact_rel,
                    "artifact_sha256": sha256_file(artifact_abs),
                }
            }
        },
        "migration": {
            "kind": "legacy-ranked-units-v4",
            "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
            "source_sha256": sha256_file(old_exec_path),
        },
    }
    exec_relative = old_exec_path.relative_to(ctx.source_root / "canonical-worker/query_eval")
    write_snapshot_json(
        ctx.staging_root / "canonical-worker/query_eval" / exec_relative,
        projected_execution,
    )

    old_res_path, old_res = ctx.artifacts.query_results[query_id]
    old_eval = old_res.get("evaluation")
    if not isinstance(old_eval, Mapping):
        raise QASourceMigrationError(f"legacy query result evaluation is invalid: {old_res_path}")
    metrics = old_eval.get("metrics", {})
    if not isinstance(metrics, Mapping):
        raise QASourceMigrationError(f"legacy query result metrics are invalid: {old_res_path}")
    write_snapshot_json(
        ctx.staging_root / "artifacts/canonical/query-results" / old_res_path.name,
        {
            "schema_version": QA_REPLAY_SOURCE_SCHEMA_VERSION,
            "evaluation": {"query_id": query_id, "metrics": dict(metrics)},
            "migration": {
                "kind": "legacy-retrieval-metrics-v1",
                "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
                "source_sha256": sha256_file(old_res_path),
                "old_answer_and_judge_excluded": True,
            },
        },
    )


def materialize_projected_source(
    *,
    destination: Path,
    ctx: QueryProjectionContext,
    current_queries: Mapping[tuple[str, str], QueryCase],
    manifest: Mapping[str, Any],
    summary: QASourceMigrationSummary,
) -> None:
    """Write all projected schema-v2 artifacts into a temp staging dir and atomically swap."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.prepare.", dir=destination.parent))
    staged_ctx = QueryProjectionContext(
        source_root=ctx.source_root,
        staging_root=staging,
        artifacts=ctx.artifacts,
        units_by_history=ctx.units_by_history,
        required_top_k=ctx.required_top_k,
    )
    try:
        for _, (old_path, old_payload) in sorted(ctx.artifacts.histories.items()):
            projected = dict(old_payload)
            projected["schema_version"] = QA_REPLAY_SOURCE_SCHEMA_VERSION
            projected["migration"] = {
                "kind": "legacy-history-wrapper-v1",
                "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
                "source_sha256": sha256_file(old_path),
            }
            write_snapshot_json(
                staging / "artifacts/canonical/history-builds" / old_path.name,
                projected,
            )
        for (source_id, query_id), current_query in sorted(current_queries.items()):
            _project_single_query(staged_ctx, source_id, query_id, current_query)

        write_snapshot_json(staging / "migration-manifest.json", manifest)
        write_snapshot_json(
            staging / "report.json",
            {
                "schema_version": REPLAY_SOURCE_REPORT_SCHEMA,
                "report_kind": "canonical_memory_evaluation",
                "query_count": summary.query_count,
                "status_counts": {"succeeded": summary.query_count},
                "campaign": {
                    **dict(ctx.artifacts.report.get("campaign", {})),
                    "migration_source_result": str(ctx.source_root),
                    "migration_manifest": "migration-manifest.json",
                    "migration_source_report_sha256": ctx.artifacts.report_sha256,
                },
                "groups": [],
            },
        )
        (staging / "EXPERIMENT_COMPLETE").write_text(
            datetime.now(UTC).isoformat() + "\n",
            encoding="utf-8",
        )
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


__all__ = [
    "LEGACY_SOURCE_SCHEMA_VERSION",
    "QA_REPLAY_SOURCE_SCHEMA_VERSION",
    "REPLAY_SOURCE_REPORT_SCHEMA",
    "LegacyArtifacts",
    "QASourceMigrationError",
    "QASourceMigrationSummary",
    "QueryProjectionContext",
    "load_legacy_artifacts",
    "materialize_projected_source",
    "read_json_artifact",
    "require_legacy_schema",
    "write_snapshot_json",
]
