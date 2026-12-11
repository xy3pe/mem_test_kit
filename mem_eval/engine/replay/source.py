"""Build a schema-v2 QA replay source from legacy canonical retrieval artifacts."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from mem_eval.benchmark.registry import parse_sampling_config
from mem_eval.common.contracts.benchmark import HistoryCase, QueryCase, SelectedBenchmarkBundle
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher.manifest import CanonicalSourcePaths, build_daily_source_registry
from mem_eval.engine.lifecycle.store_reuse_match import (
    MemoryStoreReuseError,
    persisted_unit_content,
)
from mem_eval.engine.replay.source_io import (
    LEGACY_SOURCE_SCHEMA_VERSION,
    QA_REPLAY_SOURCE_SCHEMA_VERSION,
    REPLAY_SOURCE_REPORT_SCHEMA,
    LegacyArtifacts,
    QASourceMigrationError,
    QASourceMigrationSummary,
    QueryProjectionContext,
    load_legacy_artifacts,
    materialize_projected_source,
)
from mem_eval.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER


def _current_indexes(
    selections: Mapping[str, SelectedBenchmarkBundle],
) -> tuple[dict[tuple[str, str], QueryCase], dict[tuple[str, str], HistoryCase]]:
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
        raise QASourceMigrationError(f"history {history_id} persisted_units must be an array")
    result: dict[str, str] = {}
    for unit in units:
        if not isinstance(unit, Mapping):
            raise QASourceMigrationError(f"history {history_id} persisted unit must be an object")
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
    for field_name, expected in checks.items():
        actual = str(old_query.get(field_name, ""))
        if actual != expected:
            raise QASourceMigrationError(
                f"query {current_query.query_id} changed {field_name}: "
                f"legacy={actual!r} current={expected!r}"
            )
    if str(old_payload.get("source_id", "")) != source_id:
        raise QASourceMigrationError(
            f"query {current_query.query_id} source mismatch: "
            f"legacy={old_payload.get('source_id')!r} current={source_id!r}"
        )
    if current_query.evaluation.profile_id == "unset":
        raise QASourceMigrationError(f"query {current_query.query_id} has no evaluation profile")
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
            f"query {query_id} has only {len(ranked)} ranked units; need {required_top_k}"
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


def _validate_selection_alignment(
    artifacts: LegacyArtifacts,
    current_queries: Mapping[tuple[str, str], QueryCase],
    current_histories: Mapping[tuple[str, str], HistoryCase],
) -> None:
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
    for (source_id, history_id), current_history in sorted(current_histories.items()):
        _, history_payload = artifacts.histories[history_id]
        legacy_source = str(history_payload.get("source_id", ""))
        if legacy_source != source_id:
            raise QASourceMigrationError(
                f"history {history_id} source mismatch: "
                f"legacy={legacy_source!r} current={source_id!r}"
            )
        legacy_profile = history_payload.get("context_profile_id")
        if legacy_profile is not None and str(legacy_profile) != current_history.context_profile_id:
            raise QASourceMigrationError(
                f"history {history_id} context profile mismatch: "
                f"legacy={legacy_profile!r} current={current_history.context_profile_id!r}"
            )


def _validate_queries_and_units(
    artifacts: LegacyArtifacts,
    current_queries: Mapping[tuple[str, str], QueryCase],
    current_histories: Mapping[tuple[str, str], HistoryCase],
    required_top_k: int,
) -> tuple[Counter[str], dict[str, dict[str, str]]]:
    source_query_counts: Counter[str] = Counter()
    units_by_history: dict[str, dict[str, str]] = {}
    for (source_id, query_id), current_query in sorted(current_queries.items()):
        old_path, old_payload = artifacts.queries[query_id]
        old_query = old_payload.get("query")
        if not isinstance(old_query, Mapping):
            raise QASourceMigrationError(f"legacy query artifact has no query object: {old_path}")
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
                f"legacy={old_profile!r} current={current_history.context_profile_id!r}"
            )
        if history_id not in units_by_history:
            _, history_payload = artifacts.histories[history_id]
            units_by_history[history_id] = _history_units(history_payload, history_id=history_id)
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
    return source_query_counts, units_by_history


def _projection_manifest(
    *,
    source: Path,
    artifacts: LegacyArtifacts,
    selections: Mapping[str, SelectedBenchmarkBundle],
    required_top_k: int,
    query_manifest_sha256: str,
) -> dict[str, Any]:
    source_query_counts = {
        source_id: len(bundle.queries) for source_id, bundle in sorted(selections.items())
    }
    profile_by_source = {
        source_id: sorted({query.evaluation.profile_id for query in bundle.queries})
        for source_id, bundle in sorted(selections.items())
    }
    qa_prompt_profiles_by_source = {
        source_id: sorted({query.evaluation.qa_prompt_profile_id for query in bundle.queries})
        for source_id, bundle in sorted(selections.items())
    }
    return {
        "schema_version": QA_REPLAY_SOURCE_SCHEMA_VERSION,
        "migration_kind": "legacy-retrieval-to-qa-source-v2",
        "migration_version": "1",
        "created_at": datetime.now(UTC).isoformat(),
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
        "migration_module_sha256": sha256_file(Path(__file__).resolve()),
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
    """Project a completed legacy v1 run into a lossless schema-v2 QA replay source."""
    if required_top_k <= 0:
        raise QASourceMigrationError("required_top_k must be positive")
    source = Path(source_result).expanduser().resolve()
    destination = Path(output).expanduser().resolve()
    if source == destination:
        raise QASourceMigrationError("source and output must be different directories")
    if destination.exists():
        raise QASourceMigrationError(f"output already exists: {destination}")

    artifacts = load_legacy_artifacts(source)
    current_queries, current_histories = _current_indexes(selections)
    _validate_selection_alignment(artifacts, current_queries, current_histories)
    source_query_counts, units_by_history = _validate_queries_and_units(
        artifacts, current_queries, current_histories, required_top_k
    )
    query_manifest_sha256 = canonical_sha256(
        sorted(
            (source_id, query.query_id, query.history_id)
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

    manifest = _projection_manifest(
        source=source,
        artifacts=artifacts,
        selections=selections,
        required_top_k=required_top_k,
        query_manifest_sha256=query_manifest_sha256,
    )
    ctx = QueryProjectionContext(
        source_root=source,
        staging_root=destination,
        artifacts=artifacts,
        units_by_history=units_by_history,
        required_top_k=required_top_k,
    )
    materialize_projected_source(
        destination=destination,
        ctx=ctx,
        current_queries=current_queries,
        manifest=manifest,
        summary=summary,
    )
    return summary


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for preparing a schema-v2 QA replay source."""
    parser = argparse.ArgumentParser(
        description="Prepare a schema-v2 QA replay source from a completed legacy run."
    )
    parser.add_argument("--source-result", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--sampling-config", required=True)
    parser.add_argument("--longmemeval-data", required=True)
    parser.add_argument("--locomo-questions", required=True)
    parser.add_argument("--locomo-conversations", required=True)
    parser.add_argument("--personamem-root", required=True)
    parser.add_argument("--beam-parquet", required=True)
    parser.add_argument("--required-top-k", type=int, default=100)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for preparing a schema-v2 QA replay source."""
    args = build_parser().parse_args(argv)
    sampling_path = Path(args.sampling_config).expanduser().resolve()
    longmemeval_data = Path(args.longmemeval_data).expanduser().resolve()
    source_paths = CanonicalSourcePaths(
        longmemeval_data=longmemeval_data,
        locomo_questions=Path(args.locomo_questions).expanduser().resolve(),
        locomo_conversations=Path(args.locomo_conversations).expanduser().resolve(),
        personamem_root=Path(args.personamem_root).expanduser().resolve(),
        beam_parquet=Path(args.beam_parquet).expanduser().resolve(),
    )
    required_paths = (
        sampling_path,
        longmemeval_data,
        source_paths.locomo_questions,
        source_paths.locomo_conversations,
        source_paths.personamem_root,
        source_paths.beam_parquet,
    )
    for path in required_paths:
        if path is None or not path.exists():
            raise FileNotFoundError(f"canonical input does not exist: {path}")
    sampling_config = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    if not isinstance(sampling_config, dict):
        raise ValueError("sampling config must be a mapping")
    registry = build_daily_source_registry(
        source_paths,
        {"longmemeval": {"longmemeval_s_cleaned_sha256": sha256_file(longmemeval_data)}},
    )
    requests = parse_sampling_config(sampling_config)
    selections = {
        source_id: registry.create(source_id).materialize(request)
        for source_id, request in sorted(requests.items())
    }
    summary = prepare_qa_replay_source(
        source_result=args.source_result,
        output=args.output,
        selections=selections,
        required_top_k=args.required_top_k,
        dry_run=args.dry_run,
    )
    payload = {
        "source_result": summary.source_result,
        "output": summary.output,
        "query_count": summary.query_count,
        "history_count": summary.history_count,
        "source_query_counts": dict(summary.source_query_counts),
        "query_manifest_sha256": summary.query_manifest_sha256,
        "dry_run": summary.dry_run,
    }
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return 0


__all__ = [
    "LEGACY_SOURCE_SCHEMA_VERSION",
    "QA_REPLAY_SOURCE_SCHEMA_VERSION",
    "REPLAY_SOURCE_REPORT_SCHEMA",
    "QASourceMigrationError",
    "QASourceMigrationSummary",
    "build_parser",
    "main",
    "prepare_qa_replay_source",
]


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, QASourceMigrationError, ValueError) as exc:
        sys.stderr.write(f"qa replay source preparation failed: {exc}\n")
        raise SystemExit(1) from exc
