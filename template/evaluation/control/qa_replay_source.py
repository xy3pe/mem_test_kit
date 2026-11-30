"""Build a schema-v2 QA replay source from legacy canonical retrieval artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..contracts.benchmark import HistoryCase, QueryCase, SelectedBenchmarkBundle
from ..contracts.specs import canonical_sha256
from ..model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from ..sut.observer import snapshot_value
from .canonical_launcher import retrieval_snapshot_path
from .memory_store_reuse import MemoryStoreReuseError, persisted_unit_content


LEGACY_SOURCE_SCHEMA_VERSION = 1
QA_REPLAY_SOURCE_SCHEMA_VERSION = 2
REPLAY_SOURCE_REPORT_SCHEMA = QA_REPLAY_SOURCE_SCHEMA_VERSION


class QASourceMigrationError(RuntimeError):
    """A legacy run cannot be projected into a lossless QA replay source."""


@dataclass(frozen=True)
class QASourceMigrationSummary:
    source_result: str
    output: str
    query_count: int
    history_count: int
    source_query_counts: Mapping[str, int]
    query_manifest_sha256: str
    dry_run: bool


@dataclass(frozen=True)
class _LegacyArtifacts:
    report: Mapping[str, Any]
    report_sha256: str
    histories: Mapping[str, tuple[Path, Mapping[str, Any]]]
    queries: Mapping[str, tuple[Path, Mapping[str, Any]]]
    executions: Mapping[str, tuple[Path, Mapping[str, Any]]]
    query_results: Mapping[str, tuple[Path, Mapping[str, Any]]]


def _read_json(path: Path) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QASourceMigrationError(f"cannot read JSON artifact: {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise QASourceMigrationError(f"expected JSON object: {path}")
    return payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(
        snapshot_value(payload),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    path.write_text(encoded + "\n", encoding="utf-8")


def _require_legacy_schema(payload: Mapping[str, Any], path: Path) -> None:
    if payload.get("schema_version") != LEGACY_SOURCE_SCHEMA_VERSION:
        raise QASourceMigrationError(
            f"source artifact schema must be v{LEGACY_SOURCE_SCHEMA_VERSION}: {path}"
        )


def _load_legacy_artifacts(source: Path) -> _LegacyArtifacts:
    complete = source / "EXPERIMENT_COMPLETE"
    if not complete.is_file():
        raise QASourceMigrationError(f"source run is not complete: {complete}")
    report_path = source / "report.json"
    report = _read_json(report_path)
    if report.get("report_kind") != "canonical_memory_evaluation":
        raise QASourceMigrationError("source report kind is not canonical_memory_evaluation")
    query_count = int(report.get("query_count", 0))
    if query_count <= 0:
        raise QASourceMigrationError("source report query_count must be positive")
    if report.get("status_counts") != {"succeeded": query_count}:
        raise QASourceMigrationError(
            f"source report is not fully successful: {report.get('status_counts')!r}"
        )

    histories: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((source / "artifacts/canonical/history-builds").glob("*.json")):
        payload = _read_json(path)
        _require_legacy_schema(payload, path)
        history_id = str(payload.get("history_id", "")).strip()
        if not history_id or history_id in histories:
            raise QASourceMigrationError(
                f"history artifact id is missing or duplicated: {history_id!r}"
            )
        histories[history_id] = (path, payload)

    queries: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((source / "artifacts/canonical/queries").glob("*.json")):
        payload = _read_json(path)
        _require_legacy_schema(payload, path)
        raw_query = payload.get("query")
        if not isinstance(raw_query, Mapping):
            raise QASourceMigrationError(f"query artifact has no query object: {path}")
        query_id = str(raw_query.get("query_id", "")).strip()
        if not query_id or query_id in queries:
            raise QASourceMigrationError(
                f"query artifact id is missing or duplicated: {query_id!r}"
            )
        queries[query_id] = (path, payload)

    executions: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted(
        (source / "canonical-worker/query_eval").glob("*/query_execution.json")
    ):
        payload = _read_json(path)
        _require_legacy_schema(payload, path)
        query_id = str(payload.get("query_id", "")).strip()
        if not query_id or query_id in executions:
            raise QASourceMigrationError(
                f"query execution id is missing or duplicated: {query_id!r}"
            )
        executions[query_id] = (path, payload)

    query_results: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((source / "artifacts/canonical/query-results").glob("*.json")):
        payload = _read_json(path)
        _require_legacy_schema(payload, path)
        evaluation = payload.get("evaluation")
        if not isinstance(evaluation, Mapping):
            raise QASourceMigrationError(f"query result has no evaluation object: {path}")
        query_id = str(evaluation.get("query_id", "")).strip()
        if not query_id or query_id in query_results:
            raise QASourceMigrationError(
                f"query result id is missing or duplicated: {query_id!r}"
            )
        query_results[query_id] = (path, payload)

    expected = set(queries)
    if query_count != len(queries):
        raise QASourceMigrationError(
            f"report query_count {query_count} differs from query artifacts {len(queries)}"
        )
    for name, artifacts in (
        ("query execution", executions),
        ("query result", query_results),
    ):
        if set(artifacts) != expected:
            missing = sorted(expected - set(artifacts))
            extra = sorted(set(artifacts) - expected)
            raise QASourceMigrationError(
                f"{name} artifacts differ from queries: "
                f"missing={missing[:5]} extra={extra[:5]}"
            )
    return _LegacyArtifacts(
        report=report,
        report_sha256=_sha256_file(report_path),
        histories=histories,
        queries=queries,
        executions=executions,
        query_results=query_results,
    )


def _current_indexes(
    selections: Mapping[str, SelectedBenchmarkBundle],
) -> tuple[
    dict[tuple[str, str], QueryCase],
    dict[tuple[str, str], HistoryCase],
]:
    queries: dict[tuple[str, str], QueryCase] = {}
    histories: dict[tuple[str, str], HistoryCase] = {}
    for source_id, bundle in selections.items():
        if bundle.source_id != source_id:
            raise QASourceMigrationError(
                f"selection key/source mismatch: {source_id!r} != {bundle.source_id!r}"
            )
        for query in bundle.queries:
            key = (source_id, query.query_id)
            if key in queries:
                raise QASourceMigrationError(
                    f"current selection query is duplicated: {source_id}/{query.query_id}"
                )
            queries[key] = query
        for history in bundle.histories:
            key = (source_id, history.history_id)
            if key in histories:
                raise QASourceMigrationError(
                    f"current selection history is duplicated: {source_id}/{history.history_id}"
                )
            histories[key] = history
    return queries, histories


def _history_units(history: Mapping[str, Any], *, history_id: str) -> dict[str, str]:
    units = history.get("persisted_units")
    if not isinstance(units, list):
        raise QASourceMigrationError(
            f"history {history_id} persisted_units must be an array"
        )
    result: dict[str, str] = {}
    for unit in units:
        if not isinstance(unit, Mapping):
            raise QASourceMigrationError(
                f"history {history_id} persisted unit must be an object"
            )
        unit_id = str(unit.get("id", "")).strip()
        if not unit_id or unit_id in result:
            raise QASourceMigrationError(
                f"history {history_id} unit id is missing or duplicated: {unit_id!r}"
            )
        try:
            content = persisted_unit_content(unit)
        except MemoryStoreReuseError as exc:
            raise QASourceMigrationError(
                f"history {history_id} unit {unit_id} has no content: {exc}"
            ) from exc
        result[unit_id] = content
    return result


def _validate_current_query(
    *,
    source_id: str,
    old_payload: Mapping[str, Any],
    old_query: Mapping[str, Any],
    current_query: QueryCase,
) -> None:
    checks = {
        "history_id": current_query.history_id,
        "question": current_query.question,
        "raw_family": current_query.raw_family,
        "canonical_family": current_query.canonical_family.value,
    }
    for field, expected in checks.items():
        actual = str(old_query.get(field, ""))
        if actual != expected:
            raise QASourceMigrationError(
                f"query {current_query.query_id} changed {field}: "
                f"legacy={actual!r} current={expected!r}"
            )
    if str(old_payload.get("source_id", "")) != source_id:
        raise QASourceMigrationError(
            f"query {current_query.query_id} source mismatch: "
            f"legacy={old_payload.get('source_id')!r} current={source_id!r}"
        )
    if current_query.evaluation.profile_id == "unset":
        raise QASourceMigrationError(
            f"query {current_query.query_id} has no evaluation profile"
        )
    DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(current_query, source_id=source_id)


def _validate_retrieval(
    *,
    execution: Mapping[str, Any],
    units: Mapping[str, str],
    required_top_k: int,
    query_id: str,
) -> None:
    ranked = tuple(str(value) for value in execution.get("ranked_unit_ids", ()))
    if len(ranked) < required_top_k:
        raise QASourceMigrationError(
            f"query {query_id} has only {len(ranked)} ranked units; "
            f"need {required_top_k}"
        )
    missing = [unit_id for unit_id in ranked if unit_id not in units]
    if missing:
        raise QASourceMigrationError(
            f"query {query_id} ranked units missing from history: {missing[:5]}"
        )
    session_rows = execution.get("context_session_ids")
    if not isinstance(session_rows, list) or len(session_rows) != len(ranked):
        raise QASourceMigrationError(
            f"query {query_id} context_session_ids do not align with ranked units"
        )


def _projection_manifest(
    *,
    source: Path,
    artifacts: _LegacyArtifacts,
    selections: Mapping[str, SelectedBenchmarkBundle],
    required_top_k: int,
    query_manifest_sha256: str,
) -> dict[str, Any]:
    source_query_counts = {
        source_id: len(bundle.queries) for source_id, bundle in sorted(selections.items())
    }
    profile_by_source = {
        source_id: sorted(
            {query.evaluation.profile_id for query in bundle.queries}
        )
        for source_id, bundle in sorted(selections.items())
    }
    qa_prompt_profiles_by_source = {
        source_id: sorted(
            {
                query.evaluation.qa_prompt_profile_id
                for query in bundle.queries
            }
        )
        for source_id, bundle in sorted(selections.items())
    }
    return {
        "schema_version": QA_REPLAY_SOURCE_SCHEMA_VERSION,
        "migration_kind": "legacy-retrieval-to-qa-source-v2",
        "migration_version": "1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_result": str(source),
        "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
        "source_report_sha256": artifacts.report_sha256,
        "source_query_count": len(artifacts.queries),
        "source_history_count": len(artifacts.histories),
        "query_count": sum(source_query_counts.values()),
        "history_count": sum(len(bundle.histories) for bundle in selections.values()),
        "source_query_counts": source_query_counts,
        "evaluation_profiles": profile_by_source,
        "qa_prompt_profiles": qa_prompt_profiles_by_source,
        "required_top_k": required_top_k,
        "query_manifest_sha256": query_manifest_sha256,
        "current_selection_sha256": canonical_sha256(selections),
        "migration_module_sha256": _sha256_file(Path(__file__).resolve()),
        "invariants": {
            "history_and_ranked_unit_content_preserved": True,
            "query_ids_questions_histories_must_match": True,
            "old_answer_and_judge_outputs_excluded": True,
            "memory_backends_not_accessed": True,
        },
    }


def prepare_qa_replay_source(
    *,
    source_result: str | Path,
    output: str | Path,
    selections: Mapping[str, SelectedBenchmarkBundle],
    required_top_k: int = 100,
    dry_run: bool = False,
) -> QASourceMigrationSummary:
    if required_top_k <= 0:
        raise QASourceMigrationError("required_top_k must be positive")
    source = Path(source_result).expanduser().resolve()
    destination = Path(output).expanduser().resolve()
    if source == destination:
        raise QASourceMigrationError("source and output must be different directories")
    if destination.exists():
        raise QASourceMigrationError(f"output already exists: {destination}")
    artifacts = _load_legacy_artifacts(source)
    current_queries, current_histories = _current_indexes(selections)

    legacy_query_keys = {
        (str(payload.get("source_id", "")), query_id)
        for query_id, (_, payload) in artifacts.queries.items()
    }
    if legacy_query_keys != set(current_queries):
        missing = sorted(set(current_queries) - legacy_query_keys)
        extra = sorted(legacy_query_keys - set(current_queries))
        raise QASourceMigrationError(
            "current selection and legacy query ids differ: "
            f"missing={missing[:5]} extra={extra[:5]}"
        )
    legacy_history_keys = {
        (str(payload.get("source_id", "")), history_id)
        for history_id, (_, payload) in artifacts.histories.items()
    }
    if legacy_history_keys != set(current_histories):
        missing = sorted(set(current_histories) - legacy_history_keys)
        extra = sorted(legacy_history_keys - set(current_histories))
        raise QASourceMigrationError(
            "current selection and legacy history ids differ: "
            f"missing={missing[:5]} extra={extra[:5]}"
        )

    source_query_counts: Counter[str] = Counter()
    units_by_history: dict[str, dict[str, str]] = {}
    for (source_id, history_id), current_history in sorted(current_histories.items()):
        _, history_payload = artifacts.histories[history_id]
        legacy_history_source = str(history_payload.get("source_id", ""))
        if legacy_history_source != source_id:
            raise QASourceMigrationError(
                f"history {history_id} source mismatch: "
                f"legacy={legacy_history_source!r} current={source_id!r}"
            )
        legacy_history_profile = history_payload.get("context_profile_id")
        if (
            legacy_history_profile is not None
            and str(legacy_history_profile) != current_history.context_profile_id
        ):
            raise QASourceMigrationError(
                f"history {history_id} context profile mismatch: "
                f"legacy={legacy_history_profile!r} "
                f"current={current_history.context_profile_id!r}"
            )
    for (source_id, query_id), current_query in sorted(current_queries.items()):
        old_path, old_payload = artifacts.queries[query_id]
        old_query = old_payload.get("query")
        if not isinstance(old_query, Mapping):
            raise QASourceMigrationError(
                f"legacy query artifact has no query object: {old_path}"
            )
        _validate_current_query(
            source_id=source_id,
            old_payload=old_payload,
            old_query=old_query,
            current_query=current_query,
        )
        history_id = current_query.history_id
        history_key = (source_id, history_id)
        if history_key not in current_histories:
            raise QASourceMigrationError(
                f"query {query_id} references absent current history {history_id!r}"
            )
        current_history = current_histories[history_key]
        old_profile = str(old_payload.get("context_profile_id", ""))
        if old_profile != current_history.context_profile_id:
            raise QASourceMigrationError(
                f"query {query_id} context profile mismatch: "
                f"legacy={old_profile!r} "
                f"current={current_history.context_profile_id!r}"
            )
        if history_id not in units_by_history:
            _, history_payload = artifacts.histories[history_id]
            units_by_history[history_id] = _history_units(
                history_payload,
                history_id=history_id,
            )
        execution = artifacts.executions[query_id][1]
        if str(execution.get("history_id", "")) != history_id:
            raise QASourceMigrationError(
                f"query {query_id} execution references a different history"
            )
        _validate_retrieval(
            execution=execution,
            units=units_by_history[history_id],
            required_top_k=required_top_k,
            query_id=query_id,
        )
        source_query_counts[source_id] += 1

    query_manifest_sha256 = canonical_sha256(
        sorted(
            (
                source_id,
                query.query_id,
                query.history_id,
            )
            for (source_id, _), query in current_queries.items()
        )
    )
    summary = QASourceMigrationSummary(
        source_result=str(source),
        output=str(destination),
        query_count=len(current_queries),
        history_count=len(current_histories),
        source_query_counts=dict(sorted(source_query_counts.items())),
        query_manifest_sha256=query_manifest_sha256,
        dry_run=dry_run,
    )
    if dry_run:
        return summary

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.prepare.", dir=destination.parent)
    )
    try:
        for history_id, (old_path, old_payload) in sorted(artifacts.histories.items()):
            projected = dict(old_payload)
            projected["schema_version"] = QA_REPLAY_SOURCE_SCHEMA_VERSION
            projected["migration"] = {
                "kind": "legacy-history-wrapper-v1",
                "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
                "source_sha256": _sha256_file(old_path),
            }
            _write_json(
                staging / "artifacts/canonical/history-builds" / old_path.name,
                projected,
            )

        for (source_id, query_id), current_query in sorted(current_queries.items()):
            old_path, old_payload = artifacts.queries[query_id]
            projected_query = {
                "schema_version": QA_REPLAY_SOURCE_SCHEMA_VERSION,
                "source_id": source_id,
                "history_id": current_query.history_id,
                "context_profile_id": str(old_payload.get("context_profile_id", "")),
                "query": snapshot_value(current_query),
                "migration": {
                    "kind": "legacy-query-evaluation-v1",
                    "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
                    "source_sha256": _sha256_file(old_path),
                    "legacy_gold_present": "gold" in old_payload.get("query", {}),
                },
            }
            _write_json(
                staging / "artifacts/canonical/queries" / old_path.name,
                projected_query,
            )

            old_execution_path, old_execution = artifacts.executions[query_id]
            _, history_payload = artifacts.histories[current_query.history_id]
            units = units_by_history[current_query.history_id]
            ranked_unit_ids = [
                str(value) for value in old_execution.get("ranked_unit_ids", ())
            ][:required_top_k]
            inverse: dict[str, list[str]] = {}
            for event_id, unit_ids in history_payload.get("key2ids", {}).items():
                for unit_id in unit_ids:
                    inverse.setdefault(str(unit_id), []).append(str(event_id))
            sessions = old_execution.get("context_session_ids")
            if not isinstance(sessions, list):
                raise QASourceMigrationError(
                    f"legacy query execution sessions are invalid: {old_execution_path}"
                )
            artifact_path = retrieval_snapshot_path(query_id, required_top_k)
            retrieval_payload = {
                "schema_version": 1,
                "query_id": query_id,
                "history_id": current_query.history_id,
                "status": "succeeded",
                "requested_top_n": required_top_k,
                "returned_count": len(ranked_unit_ids),
                "public_wall_ms": float(
                    old_execution.get("memory_retrieval_e2e_wall_ms", 0.0)
                ),
                "storage_recall_wall_ms": float(
                    old_execution.get("storage_recall_wall_ms", 0.0)
                ),
                "ranked_unit_ids": ranked_unit_ids,
                "ranked_items": [],
                "contents": [units[unit_id] for unit_id in ranked_unit_ids],
                "events_by_item": [
                    inverse.get(unit_id, []) for unit_id in ranked_unit_ids
                ],
                "context_session_ids": sessions[:required_top_k],
                "native_result": {},
            }
            artifact = staging / "artifacts" / artifact_path
            _write_json(artifact, retrieval_payload)
            projected_execution = {
                "schema_version": 4,
                "query_id": query_id,
                "history_id": current_query.history_id,
                "cutoffs": {
                    str(required_top_k): {
                        "retrieval": {
                            "status": "succeeded",
                            "requested_top_n": required_top_k,
                            "artifact_path": artifact_path,
                            "artifact_sha256": _sha256_file(artifact),
                        }
                    }
                },
                "migration": {
                    "kind": "legacy-ranked-units-v4",
                    "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
                    "source_sha256": _sha256_file(old_execution_path),
                },
            }
            execution_relative = old_execution_path.relative_to(
                source / "canonical-worker/query_eval"
            )
            _write_json(
                staging / "canonical-worker/query_eval" / execution_relative,
                projected_execution,
            )

            old_result_path, old_result = artifacts.query_results[query_id]
            old_evaluation = old_result.get("evaluation")
            if not isinstance(old_evaluation, Mapping):
                raise QASourceMigrationError(
                    f"legacy query result evaluation is invalid: {old_result_path}"
                )
            metrics = old_evaluation.get("metrics", {})
            if not isinstance(metrics, Mapping):
                raise QASourceMigrationError(
                    f"legacy query result metrics are invalid: {old_result_path}"
                )
            _write_json(
                staging / "artifacts/canonical/query-results" / old_result_path.name,
                {
                    "schema_version": QA_REPLAY_SOURCE_SCHEMA_VERSION,
                    "evaluation": {
                        "query_id": query_id,
                        "metrics": dict(metrics),
                    },
                    "migration": {
                        "kind": "legacy-retrieval-metrics-v1",
                        "source_schema_version": LEGACY_SOURCE_SCHEMA_VERSION,
                        "source_sha256": _sha256_file(old_result_path),
                        "old_answer_and_judge_excluded": True,
                    },
                },
            )

        manifest = _projection_manifest(
            source=source,
            artifacts=artifacts,
            selections=selections,
            required_top_k=required_top_k,
            query_manifest_sha256=query_manifest_sha256,
        )
        _write_json(staging / "migration-manifest.json", manifest)
        _write_json(
            staging / "report.json",
            {
                "schema_version": REPLAY_SOURCE_REPORT_SCHEMA,
                "report_kind": "canonical_memory_evaluation",
                "query_count": summary.query_count,
                "status_counts": {"succeeded": summary.query_count},
                "campaign": {
                    **dict(artifacts.report.get("campaign", {})),
                    "migration_source_result": str(source),
                    "migration_manifest": "migration-manifest.json",
                    "migration_source_report_sha256": artifacts.report_sha256,
                },
                "groups": [],
            },
        )
        (staging / "EXPERIMENT_COMPLETE").write_text(
            datetime.now(timezone.utc).isoformat() + "\n",
            encoding="utf-8",
        )
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return summary


__all__ = [
    "LEGACY_SOURCE_SCHEMA_VERSION",
    "QA_REPLAY_SOURCE_SCHEMA_VERSION",
    "QASourceMigrationError",
    "QASourceMigrationSummary",
    "prepare_qa_replay_source",
]
