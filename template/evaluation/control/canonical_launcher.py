"""Canonical multi-dataset launcher for history/query evaluation jobs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..benchmark.source import (
    DatasetSource,
    SourceRegistry,
    SourceSelectionRequest,
    parse_sampling_config,
)
from ..benchmark.task_family import DEFAULT_TASK_FAMILY_MAP
from ..contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from ..contracts.benchmark import ResponseContract
from ..contracts.specs import ArtifactRef, canonical_json_bytes, canonical_sha256
from ..metrics.add_usage import sum_add_usage
from ..metrics.evaluation_report import CANONICAL_CUTOFFS, QueryEvaluation
from ..storage.artifact_store import ArtifactStore
from ..storage.evaluation_jobs import (
    EvaluationJob,
    EvaluationJobSnapshot,
    EvaluationJobStore,
)
from ..storage.run_store import RunStore
from ..sut.observer import snapshot_value
from .history_query_scheduler import (
    HistoryQueryScheduler,
    HistoryQueryWorkerOutcome,
    HistoryQueryWorkerPool,
    HistoryQueryWorkerResult,
)
from .memory_store_reuse import READONLY_REUSE_PURPOSE
from .history_store_cache import (
    HistoryStoreSnapshot,
    load_snapshot_manifest,
    materialize_reused_history_builds,
)


class CanonicalLauncherError(RuntimeError):
    """Canonical run preparation or execution failed."""


DAILY_V1_SOURCE_VERSIONS = {
    "beam": "b2da22eac88bb0874c64665f13457eb99835774a",
    "locomo_refined": "887091190789e8d6760e70b9edd696539923dc4f",
    "personamem": "d29d91d016add354e459dfeb0d24af08bc402e2a",
}


@dataclass(frozen=True)
class CanonicalRunIdentity:
    run_id: str
    attempt_id: str
    method_fingerprint: str
    deployment_id: str

    def __post_init__(self) -> None:
        if not all(
            (
                self.run_id,
                self.attempt_id,
                self.method_fingerprint,
                self.deployment_id,
            )
        ):
            raise ValueError("canonical run identity fields are required")


def canonical_run_identity_from_payload(
    payload: Mapping[str, Any],
    *,
    run_id: str,
    attempt_id: str,
    selection_manifest_sha256: str,
) -> CanonicalRunIdentity:
    try:
        method_fingerprint = str(payload["method_fingerprint"])
        deployment_id = str(payload["runtime_deployment_id"])
        selection_binding = str(
            payload["method_manifest"]["protocol"]["parameters"][
                "sample_selection_sha256"
            ]
        )
    except (KeyError, TypeError) as exc:
        raise CanonicalLauncherError(
            "identity cannot bind canonical selection identity"
        ) from exc
    if selection_binding != selection_manifest_sha256:
        raise CanonicalLauncherError(
            "identity sample selection does not match canonical selection manifest"
        )
    return CanonicalRunIdentity(
        run_id=run_id,
        attempt_id=attempt_id,
        method_fingerprint=method_fingerprint,
        deployment_id=deployment_id,
    )


@dataclass(frozen=True)
class CanonicalSourcePaths:
    longmemeval_data: Path | None
    locomo_questions: Path | None
    locomo_conversations: Path | None
    personamem_root: Path | None
    beam_parquet: Path | None
    daily_v1_catalog_root: Path | None = None


@dataclass(frozen=True)
class CanonicalArtifacts:
    selection_path: str
    history_paths: Mapping[str, str]
    query_paths: Mapping[str, str]
    history_sample_ids: Mapping[str, int]


@dataclass(frozen=True)
class CanonicalPreparation:
    artifacts: CanonicalArtifacts
    enqueued: int


@dataclass(frozen=True)
class CanonicalRunResult:
    jobs: HistoryQueryWorkerResult
    snapshot: EvaluationJobSnapshot
    report_json: str
    report_markdown: str
    complete: bool


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(
                snapshot_value(payload),
                handle,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _history_artifact_path(history_id: str) -> str:
    return (
        "canonical/histories/"
        + canonical_sha256({"schema_version": 1, "history_id": history_id})
        + ".json"
    )


def _query_artifact_path(query_id: str) -> str:
    return (
        "canonical/queries/"
        + canonical_sha256({"schema_version": 1, "query_id": query_id})
        + ".json"
    )


def history_build_path(history_id: str) -> str:
    return (
        "canonical/history-builds/"
        + canonical_sha256({"schema_version": 1, "history_id": history_id})
        + ".json"
    )


def history_query_index_path(history_id: str) -> str:
    return (
        "canonical/history-query-indexes/"
        + canonical_sha256({"schema_version": 1, "history_id": history_id})
        + ".json"
    )


def query_result_path(query_id: str) -> str:
    return (
        "canonical/query-results/"
        + canonical_sha256({"schema_version": 1, "query_id": query_id})
        + ".json"
    )


def retrieval_snapshot_path(query_id: str, top_n: int) -> str:
    return (
        "canonical/retrievals/"
        f"{canonical_sha256({'schema_version': 1, 'query_id': query_id})}"
        f"-top{int(top_n)}.json"
    )


def selection_index_path() -> str:
    return "canonical/selection.json"


def _source_queries(
    selections: Mapping[str, SelectedBenchmarkBundle],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for source_id in sorted(selections):
        bundle = selections[source_id]
        for query in bundle.queries:
            rows.append(
                {
                    "source_id": bundle.source_id,
                    "source_version": bundle.source_version,
                    "context_profile_id": bundle.context_profile.profile_id,
                    **snapshot_value(query),
                }
            )
    return sorted(rows, key=lambda item: (item["source_id"], item["query_id"]))


def selection_digest(selections: Mapping[str, SelectedBenchmarkBundle]) -> str:
    return canonical_sha256(
        {
            source_id: canonical_sha256(bundle)
            for source_id, bundle in sorted(selections.items())
        }
    )


def query_manifest_sha256(
    selections: Mapping[str, SelectedBenchmarkBundle],
) -> str:
    return canonical_sha256(_source_queries(selections))


def _require_equal(actual: str, expected: object, name: str) -> None:
    if actual != str(expected):
        raise CanonicalLauncherError(
            f"frozen selection {name} mismatch: expected {expected!s}, got {actual}"
        )


def validate_frozen_selection(
    selections: Mapping[str, SelectedBenchmarkBundle],
    manifest: Mapping[str, Any],
) -> None:
    key = manifest.get("selection_key")
    if not isinstance(key, str) or not key.strip():
        raise CanonicalLauncherError("frozen selection key must be non-empty")
    _require_equal(
        selection_digest(selections), manifest.get("selection_digest"), "selection_digest"
    )
    _require_equal(
        query_manifest_sha256(selections),
        manifest.get("query_manifest_sha256"),
        "query_manifest_sha256",
    )
    raw_sources = manifest.get("sources")
    if not isinstance(raw_sources, Mapping) or set(raw_sources) != set(selections):
        raise CanonicalLauncherError("frozen selection source set differs")
    for source_id, bundle in sorted(selections.items()):
        source_payload = raw_sources.get(source_id)
        if not isinstance(source_payload, Mapping):
            raise CanonicalLauncherError(
                f"frozen selection is missing source {source_id}"
            )
        _require_equal(
            canonical_sha256(bundle),
            source_payload.get("bundle_sha256"),
            f"{source_id}.bundle_sha256",
        )
        _require_equal(
            str(len(bundle.histories)),
            source_payload.get("history_count"),
            f"{source_id}.history_count",
        )
        _require_equal(
            str(len(bundle.queries)),
            source_payload.get("query_count"),
            f"{source_id}.query_count",
        )


def history_from_mapping(payload: Mapping[str, Any]) -> HistoryCase:
    return HistoryCase(
        history_id=str(payload["history_id"]),
        dataset_id=str(payload["dataset_id"]),
        source_version=str(payload["source_version"]),
        context_profile_id=str(payload["context_profile_id"]),
        scope_org=str(payload["scope_org"]),
        scope_user=str(payload["scope_user"]),
        events=tuple(
            HistoryEvent(
                event_id=str(item["event_id"]),
                turn_id=str(item["turn_id"]),
                session_id=str(item["session_id"]),
                role=str(item["role"]),
                content=str(item["content"]),
                timestamp=item.get("timestamp"),
                metadata=dict(item.get("metadata", {})),
            )
            for item in payload["events"]
        ),
        metadata=dict(payload.get("metadata", {})),
    )


def query_from_mapping(payload: Mapping[str, Any]) -> QueryCase:
    evaluation = payload.get("evaluation")
    if not isinstance(evaluation, Mapping):
        raise ValueError("query artifact requires evaluation object")
    try:
        qa_prompt_profile_id = str(evaluation["qa_prompt_profile_id"])
    except KeyError as exc:
        raise ValueError(
            "query artifact requires evaluation.qa_prompt_profile_id"
        ) from exc
    return QueryCase(
        query_id=str(payload["query_id"]),
        history_id=str(payload["history_id"]),
        question=str(payload["question"]),
        canonical_family=TaskFamily(str(payload["canonical_family"])),
        raw_family=str(payload["raw_family"]),
        response_contract=ResponseContract(str(payload["response_contract"])),
        question_time=payload.get("question_time"),
        evaluation=EvaluationSpec(
            profile_id=str(evaluation["profile_id"]),
            qa_prompt_profile_id=qa_prompt_profile_id,
            reference_answers=tuple(
                str(item) for item in evaluation.get("reference_answers", ())
            ),
            rubric_items=tuple(
                str(item) for item in evaluation.get("rubric_items", ())
            ),
            answer_options=tuple(
                str(item) for item in evaluation.get("answer_options", ())
            ),
            metadata=dict(evaluation.get("metadata", {})),
        ),
        evidence_event_ids=tuple(str(item) for item in payload.get("evidence_event_ids", ())),
        answer_session_ids=tuple(str(item) for item in payload.get("answer_session_ids", ())),
        tags=dict(payload.get("tags", {})),
        metadata=dict(payload.get("metadata", {})),
    )


def _selection_from_mapping(payload: Mapping[str, Any]) -> SelectedBenchmarkBundle:
    context = ContextProfile(
        profile_id=str(payload["context_profile"]["profile_id"]),
        source_variant=str(payload["context_profile"]["source_variant"]),
        token_budget=payload["context_profile"].get("token_budget"),
        description=str(payload["context_profile"].get("description", "")),
    )
    diagnostics = payload["diagnostics"]
    return SelectedBenchmarkBundle(
        source_id=str(payload["source_id"]),
        source_version=str(payload["source_version"]),
        mapping_version=str(payload["mapping_version"]),
        context_profile=context,
        sampling_algorithm_version=str(payload["sampling_algorithm_version"]),
        histories=tuple(history_from_mapping(item) for item in payload["histories"]),
        queries=tuple(query_from_mapping(item) for item in payload["queries"]),
        diagnostics=SelectionDiagnostics(
            requested_query_count_by_family=dict(
                diagnostics["requested_query_count_by_family"]
            ),
            eligible_query_count_by_family=dict(
                diagnostics["eligible_query_count_by_family"]
            ),
            actual_query_count_by_family=dict(
                diagnostics["actual_query_count_by_family"]
            ),
            candidate_history_count_by_family=dict(
                diagnostics["candidate_history_count_by_family"]
            ),
            selected_history_count_by_family=dict(
                diagnostics["selected_history_count_by_family"]
            ),
            selected_history_count=int(diagnostics["selected_history_count"]),
            history_reuse_count=int(diagnostics["history_reuse_count"]),
            sampling_algorithm_version=str(
                diagnostics["sampling_algorithm_version"]
            ),
            mapping_version=str(diagnostics["mapping_version"]),
            context_profile_id=str(diagnostics["context_profile_id"]),
            random_tie_break_digest=str(diagnostics["random_tie_break_digest"]),
            capacity_failures=tuple(
                str(item) for item in diagnostics.get("capacity_failures", ())
            ),
        ),
    )


def load_selection_index(
    artifact_store: ArtifactStore,
    ref: ArtifactRef,
) -> CanonicalArtifacts:
    payload = artifact_store.read_json(ref)
    if not isinstance(payload, Mapping) or payload.get("schema_version") != 1:
        raise CanonicalLauncherError("canonical selection index is invalid")
    return CanonicalArtifacts(
        selection_path=ref.path,
        history_paths={str(k): str(v) for k, v in payload["history_paths"].items()},
        query_paths={str(k): str(v) for k, v in payload["query_paths"].items()},
        history_sample_ids={
            str(k): int(v) for k, v in payload["history_sample_ids"].items()
        },
    )

def _put_or_validate_json(
    artifact_store: ArtifactStore,
    relative_path: str,
    payload: Mapping[str, Any],
) -> ArtifactRef:
    expected = canonical_json_bytes(payload) + b"\n"
    target = artifact_store.root / relative_path
    if target.is_file():
        actual = target.read_bytes()
        if actual != expected:
            raise CanonicalLauncherError(
                f"immutable canonical artifact differs: {relative_path}"
            )
        return ArtifactRef(
            path=relative_path,
            sha256=hashlib.sha256(actual).hexdigest(),
            size=len(actual),
            media_type="application/json",
        )
    return artifact_store.put_json(relative_path, payload)


def _write_selection_artifacts(
    artifact_store: ArtifactStore,
    *,
    identity: CanonicalRunIdentity,
    selections: Mapping[str, SelectedBenchmarkBundle],
    frozen_manifest_sha256: str,
    storage_namespace_run_id: str | None = None,
) -> ArtifactRef:
    scope_run_id = str(storage_namespace_run_id or identity.run_id)
    all_histories = sorted(
        (
            (source_id, history)
            for source_id, bundle in selections.items()
            for history in bundle.histories
        ),
        key=lambda item: item[1].history_id,
    )
    sample_ids = {
        history.history_id: index
        for index, (_source_id, history) in enumerate(all_histories)
    }
    history_paths: dict[str, str] = {}
    query_paths: dict[str, str] = {}
    for source_id, history in all_histories:
        history_path = _history_artifact_path(history.history_id)
        history_paths[history.history_id] = history_path
        _put_or_validate_json(
            artifact_store,
            history_path,
            {
                "schema_version": 2,
                "source_id": source_id,
                "context_profile_id": history.context_profile_id,
                "sample_id": sample_ids[history.history_id],
                "runtime_scope": {
                    "org": f"eval:{scope_run_id}:{history.scope_org}",
                    "user": history.scope_user,
                },
                "history": snapshot_value(history),
                "queries": [
                    {"query_id": query.query_id, "answer_session_ids": query.answer_session_ids}
                    for query in selections[source_id].queries
                    if query.history_id == history.history_id
                ],
            },
        )
    for source_id, bundle in selections.items():
        for query in bundle.queries:
            query_path = _query_artifact_path(query.query_id)
            query_paths[query.query_id] = query_path
            _put_or_validate_json(
                artifact_store,
                query_path,
                {
                    "schema_version": 2,
                    "source_id": source_id,
                    "history_id": query.history_id,
                    "context_profile_id": bundle.context_profile.profile_id,
                    "query": snapshot_value(query),
                },
            )
    return _put_or_validate_json(
        artifact_store,
        selection_index_path(),
        {
            "schema_version": 1,
            "run_id": identity.run_id,
            "attempt_id": identity.attempt_id,
            "method_fingerprint": identity.method_fingerprint,
            "deployment_id": identity.deployment_id,
            "frozen_manifest_sha256": frozen_manifest_sha256,
            "selection_digest": selection_digest(selections),
            "query_manifest_sha256": query_manifest_sha256(selections),
            "source_summaries": {
                source_id: {
                    "source_version": bundle.source_version,
                    "mapping_version": bundle.mapping_version,
                    "context_profile_id": bundle.context_profile.profile_id,
                    "history_count": len(bundle.histories),
                    "query_count": len(bundle.queries),
                    "qa_prompt_profile_ids": sorted(
                        {
                            query.evaluation.qa_prompt_profile_id
                            for query in bundle.queries
                        }
                    ),
                    "diagnostics": snapshot_value(bundle.diagnostics),
                }
                for source_id, bundle in sorted(selections.items())
            },
            "history_paths": history_paths,
            "query_paths": query_paths,
            "history_sample_ids": sample_ids,
        },
    )


def build_daily_source_registry(
    paths: CanonicalSourcePaths,
    raw_inputs: Mapping[str, Any],
    *,
    longmemeval_top_k: int = 200,
    longmemeval_answer_cutoffs: tuple[int, ...] = (50, 200),
    longmemeval_dialogue_turn_max_chars: int = 4096,
    longmemeval_granularity: str = "turn",
) -> SourceRegistry:
    from ..benchmark.beam_source import BEAMSource
    from ..benchmark.daily_v1_catalog_source import (
        CATALOG_EXTENDED_SOURCES,
        DailyV1CatalogSource,
    )
    from ..benchmark.locomo_refined_source import LoCoMoRefinedSource
    from ..benchmark.longmemeval_adapter import LongMemEvalDataset
    from ..benchmark.longmemeval_source import LongMemEvalSource
    from ..benchmark.personamem_source import PersonaMemSource

    locomo_hash = DAILY_V1_SOURCE_VERSIONS["locomo_refined"]
    personamem_hash = DAILY_V1_SOURCE_VERSIONS["personamem"]

    registry = SourceRegistry()

    def longmemeval() -> DatasetSource:
        path = paths.longmemeval_data
        if path is None:
            raise CanonicalLauncherError("LongMemEval source requires --longmemeval-data")
        long_hash = raw_inputs["longmemeval"]["longmemeval_s_cleaned_sha256"]
        _require_equal(_sha256_file(path), long_hash, "longmemeval data hash")
        dataset = LongMemEvalDataset(
            path=str(path),
            samples=None,
            granularity=longmemeval_granularity,
            top_k=longmemeval_top_k,
            answer_cutoff=longmemeval_answer_cutoffs[0],
            answer_cutoffs=longmemeval_answer_cutoffs,
            dialogue_turn_max_chars=longmemeval_dialogue_turn_max_chars,
        )
        return LongMemEvalSource(
            source_version=long_hash,
            datasets={"longmemeval_s": dataset},
            family_map=DEFAULT_TASK_FAMILY_MAP,
        )

    def locomo() -> DatasetSource:
        for field, path in (
            ("questions_sha256", paths.locomo_questions),
            ("conversations_sha256", paths.locomo_conversations),
        ):
            if path is None:
                raise CanonicalLauncherError(f"LoCoMo source requires input for {field}")
            _require_equal(_sha256_file(path), raw_inputs["locomo_refined"][field], field)
        return LoCoMoRefinedSource(
            source_version=locomo_hash,
            questions_path=paths.locomo_questions,
            conversations_path=paths.locomo_conversations,
            family_map=DEFAULT_TASK_FAMILY_MAP,
        )

    def personamem() -> DatasetSource:
        if paths.personamem_root is None:
            raise CanonicalLauncherError("PersonaMem source requires --personamem-root")
        return PersonaMemSource(
            source_version=personamem_hash,
            dataset_root=paths.personamem_root,
            family_map=DEFAULT_TASK_FAMILY_MAP,
        )

    def beam() -> DatasetSource:
        if paths.beam_parquet is None:
            raise CanonicalLauncherError("BEAM source requires --beam-parquet")
        _require_equal(
            _sha256_file(paths.beam_parquet),
            raw_inputs["beam"]["100k_parquet_sha256"],
            "BEAM parquet hash",
        )
        return BEAMSource.from_parquet(
            source_version=beam_hash,
            paths_by_profile={"100k": paths.beam_parquet},
            family_map=DEFAULT_TASK_FAMILY_MAP,
        )

    registry.register("longmemeval", longmemeval)
    registry.register("locomo_refined", locomo)
    registry.register("personamem", personamem)
    registry.register("beam", beam)
    beam_hash = DAILY_V1_SOURCE_VERSIONS["beam"]

    for _ext_src in sorted(CATALOG_EXTENDED_SOURCES):

        def _make_catalog_source(src_id: str = _ext_src) -> DatasetSource:
            cat_root = paths.daily_v1_catalog_root
            if cat_root is None:
                raise CanonicalLauncherError(
                    f"{src_id} source requires --daily-v1-catalog"
                )
            raw_entry = raw_inputs.get(src_id)
            if isinstance(raw_entry, Mapping):
                expected_manifest = raw_entry.get("manifest_sha256")
                if expected_manifest:
                    _require_equal(
                        _sha256_file(cat_root / "daily-v1-manifest.json"),
                        str(expected_manifest),
                        f"{src_id} daily-v1 manifest hash",
                    )
                expected_details = raw_entry.get("query_details_sha256")
                if expected_details:
                    _require_equal(
                        _sha256_file(cat_root / "daily-v1-query-details.jsonl"),
                        str(expected_details),
                        f"{src_id} daily-v1 query details hash",
                    )
                src_version = str(
                    expected_details or expected_manifest or f"{src_id}-daily-v1"
                )
            else:
                src_version = f"{src_id}-daily-v1"
            return DailyV1CatalogSource(
                source_id=src_id,
                catalog_root=cat_root,
                source_version=src_version,
            )

        registry.register(_ext_src, _make_catalog_source)

    return registry


def materialize_daily_selection(
    *,
    sampling_config: Mapping[str, Any],
    source_registry: SourceRegistry,
    frozen_manifest: Mapping[str, Any],
) -> dict[str, SelectedBenchmarkBundle]:
    requests = parse_sampling_config(
        sampling_config, selection_key=frozen_manifest.get("selection_key")
    )
    selections = {
        source_id: source_registry.create(source_id).materialize(request)
        for source_id, request in sorted(requests.items())
    }
    validate_frozen_selection(selections, frozen_manifest)
    return selections


def history_subset(
    selections: Mapping[str, SelectedBenchmarkBundle],
    history_ids: Sequence[str],
) -> dict[str, SelectedBenchmarkBundle]:
    requested = {
        history_id.strip()
        for history_id in history_ids
        if history_id.strip()
    }
    if not requested:
        raise CanonicalLauncherError("history subset must not be empty")
    available = {
        history.history_id
        for bundle in selections.values()
        for history in bundle.histories
    }
    missing = sorted(requested - available)
    if missing:
        raise CanonicalLauncherError(
            f"history is not selected: {', '.join(missing)}"
        )

    result: dict[str, SelectedBenchmarkBundle] = {}
    for source_id, bundle in sorted(selections.items()):
        histories = tuple(
            history
            for history in bundle.histories
            if history.history_id in requested
        )
        if not histories:
            continue
        queries = tuple(
            query for query in bundle.queries if query.history_id in requested
        )
        histories_without_queries = sorted(
            history.history_id
            for history in histories
            if not any(query.history_id == history.history_id for query in queries)
        )
        if histories_without_queries:
            raise CanonicalLauncherError(
                "selected history has no queries: "
                + ", ".join(histories_without_queries)
            )
        selected_histories: dict[str, set[str]] = {}
        for query in queries:
            selected_histories.setdefault(query.raw_family, set()).add(
                query.history_id
            )
        diagnostics = replace(
            bundle.diagnostics,
            actual_query_count_by_family=dict(
                sorted(Counter(query.raw_family for query in queries).items())
            ),
            selected_history_count_by_family={
                family: len(ids)
                for family, ids in sorted(selected_histories.items())
            },
            selected_history_count=len(histories),
            history_reuse_count=0,
            capacity_failures=(),
        )
        result[source_id] = replace(
            bundle,
            histories=histories,
            queries=queries,
            diagnostics=diagnostics,
        )
    return result


def smoke_selection(
    selections: Mapping[str, SelectedBenchmarkBundle],
    *,
    source_id: str,
    history_events: int,
    queries: int,
    query_id: str | None = None,
) -> dict[str, SelectedBenchmarkBundle]:
    """Keep one deterministic query path while exercising the full run chain."""
    if history_events <= 0 or queries <= 0:
        raise ValueError("smoke history events and queries must be positive")
    bundle = selections.get(source_id)
    if bundle is None:
        raise ValueError(f"smoke source is not selected: {source_id}")

    for history in sorted(bundle.histories, key=lambda item: item.history_id):
        history_queries = sorted(
            (
                query
                for query in bundle.queries
                if query.history_id == history.history_id
            ),
            key=lambda item: item.query_id,
        )
        if not history_queries:
            continue
        event_by_id = {event.event_id: event for event in history.events}
        selected_query = next(
            (
                query
                for query in history_queries
                if (query_id is None or query.query_id == query_id)
                and 0 < len(query.evidence_event_ids) <= history_events
                and len(history.events) >= history_events
                and all(
                    event_id in event_by_id
                    for event_id in query.evidence_event_ids
                )
            ),
            None,
        )
        if selected_query is None:
            continue
        evidence = [
            event_by_id[event_id]
            for event_id in selected_query.evidence_event_ids
            if event_id in event_by_id
        ]
        evidence_ids = {event.event_id for event in evidence}
        remaining = [
            event
            for event in history.events
            if event.event_id not in evidence_ids
        ]
        kept = {event.event_id for event in (evidence + remaining)[:history_events]}
        kept_events = tuple(event for event in history.events if event.event_id in kept)
        kept_event_ids = {event.event_id for event in kept_events}
        kept_queries = (selected_query, *(
            query
            for query in history_queries
            if query != selected_query and set(query.evidence_event_ids) <= kept_event_ids
        ))[:queries]
        if not kept_queries:
            continue
        return {
            source_id: replace(
                bundle,
                histories=(replace(history, events=kept_events),),
                queries=kept_queries,
            )
        }
    raise ValueError(
        f"no query with in-history evidence is available for smoke source: {source_id}"
    )


logger = logging.getLogger(__name__)


def _release_milvus_enabled() -> bool:
    raw = os.getenv("CANONICAL_RELEASE_MILVUS_COLLECTIONS", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class _MilvusCollectionReleaser:
    """Losslessly unload settled history Milvus collections from QueryNode RAM."""

    def __init__(
        self, client_factory: Callable[[str], Any] | None = None
    ) -> None:
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._clients: dict[str, Any] = {}

    def _get_client(self, uri: str) -> Any:
        client = self._clients.get(uri)
        if client is not None:
            return client
        if self._client_factory is not None:
            client = self._client_factory(uri)
        else:
            from pymilvus import MilvusClient

            client = MilvusClient(uri=uri)
        self._clients[uri] = client
        return client

    def release(self, uri: str, collections: Sequence[str]) -> list[str]:
        if not uri.startswith(("http://", "https://")):
            return []
        unique = tuple(dict.fromkeys(c for c in collections if c))
        if not unique:
            return []
        released: list[str] = []
        with self._lock:
            client = self._get_client(uri)
            has_collection = getattr(client, "has_collection", None)
            release_collection = getattr(client, "release_collection", None)
            if not callable(release_collection):
                return []
            for name in unique:
                try:
                    if callable(has_collection) and not has_collection(
                        collection_name=name
                    ):
                        continue
                    release_collection(collection_name=name)
                    released.append(name)
                except Exception as exc:
                    if "collection not found" in str(exc).lower():
                        continue
                    logger.warning(
                        "Failed to release Milvus collection %s at %s: %s",
                        name,
                        uri,
                        exc,
                    )
        return released

    def ensure_loaded(self, uri: str, collections: Sequence[str]) -> list[str]:
        if not uri.startswith(("http://", "https://")):
            return []
        unique = tuple(dict.fromkeys(c for c in collections if c))
        if not unique:
            return []
        loaded: list[str] = []
        with self._lock:
            client = self._get_client(uri)
            has_collection = getattr(client, "has_collection", None)
            load_collection = getattr(client, "load_collection", None)
            if not callable(load_collection):
                return []
            for name in unique:
                try:
                    if callable(has_collection) and not has_collection(
                        collection_name=name
                    ):
                        continue
                    load_collection(collection_name=name)
                    loaded.append(name)
                except Exception as exc:
                    if "collection not found" in str(exc).lower():
                        continue
                    logger.warning(
                        "Failed to load Milvus collection %s at %s: %s",
                        name,
                        uri,
                        exc,
                    )
        return loaded

    def close(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


class CanonicalLauncher:
    def __init__(
        self,
        *,
        identity: CanonicalRunIdentity,
        run_store: RunStore,
        artifact_store: ArtifactStore,
        experiment_root: Path,
        selections: Mapping[str, SelectedBenchmarkBundle],
        frozen_manifest_sha256: str,
        job_worker_command: Sequence[str],
        workers: int,
        lease_seconds: float,
        poll_seconds: float = 1.0,
        reuse_result_root: str | Path | None = None,
        reuse_run_id: str | None = None,
        reused_history_store_dir: str | Path | None = None,
        should_stop: Callable[[], bool] | None = None,
        worker_runtime=None,
        milvus_client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        if workers <= 0 or lease_seconds <= 0 or poll_seconds <= 0:
            raise ValueError("workers, lease, and poll interval must be positive")
        reuse_root_value = (
            str(Path(reuse_result_root).expanduser().resolve())
            if reuse_result_root
            else ""
        )
        reuse_run_value = (reuse_run_id or "").strip()
        if bool(reuse_root_value) != bool(reuse_run_value):
            raise ValueError(
                "reuse result root and run id must be supplied together"
            )
        self.identity = identity
        self.run_store = run_store
        self.artifact_store = artifact_store
        self.experiment_root = experiment_root
        self.selections = dict(selections)
        self.frozen_manifest_sha256 = frozen_manifest_sha256
        self.job_worker_command = tuple(job_worker_command)
        self.workers = workers
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self.reuse_result_root = reuse_root_value
        self.reuse_run_id = reuse_run_value
        self._reused_snapshot: HistoryStoreSnapshot | None = (
            load_snapshot_manifest(reused_history_store_dir)
            if reused_history_store_dir
            else None
        )
        self.should_stop = should_stop
        self.worker_runtime = worker_runtime
        self.job_store = EvaluationJobStore(run_store)
        self.scheduler = HistoryQueryScheduler(identity.run_id, self.job_store)
        self.artifacts: CanonicalArtifacts | None = None
        self._release_lock = threading.Lock()
        self._released_histories: set[str] = set()
        self._load_lock = threading.Lock()
        self._loaded_reused_histories: set[str] = set()
        self._milvus_releaser = _MilvusCollectionReleaser(milvus_client_factory)

    def prepare(self) -> CanonicalPreparation:
        self.run_store.register_run(
            self.identity.run_id,
            self.identity.method_fingerprint,
            self.identity.deployment_id,
            self.identity.attempt_id,
            status="running",
        )
        ref = _write_selection_artifacts(
            self.artifact_store,
            identity=self.identity,
            selections=self.selections,
            frozen_manifest_sha256=self.frozen_manifest_sha256,
            storage_namespace_run_id=(
                self._reused_snapshot.source_run_id
                if self._reused_snapshot is not None
                else None
            ),
        )
        self.artifacts = load_selection_index(self.artifact_store, ref)
        enqueued = 0
        for bundle in self.selections.values():
            enqueued += self.scheduler.enqueue_bundle(bundle)
        if self._reused_snapshot is not None:
            source_by_history = {
                history.history_id: source_id
                for source_id, bundle in self.selections.items()
                for history in bundle.histories
            }
            materialize_reused_history_builds(
                self._reused_snapshot,
                run_id=self.identity.run_id,
                experiment_root=self.experiment_root,
                artifact_root=self.artifact_store.root,
                job_store=self.job_store,
                source_by_history=source_by_history,
            )
        return CanonicalPreparation(artifacts=self.artifacts, enqueued=enqueued)

    def run(self) -> CanonicalRunResult:
        if self.artifacts is None:
            self.prepare()
        pool = HistoryQueryWorkerPool(
            self.scheduler,
            self._execute_job,
            workers=self.workers,
            lease_seconds=self.lease_seconds,
            poll_seconds=self.poll_seconds,
            should_stop=self.should_stop,
            on_job_finished=self._maybe_release_settled_history,
        )
        try:
            jobs = pool.run()
        finally:
            self._milvus_releaser.close()
        snapshot = self.scheduler.status()
        readonly_references = tuple(
            item
            for item in self.run_store.list_active_memory_store_references()
            if item[1] == self.identity.run_id
            and item[2] == READONLY_REUSE_PURPOSE
        )
        evaluations = self._collect_evaluations()
        from ..metrics.evaluation_report import (
            build_evaluation_report,
            write_evaluation_report,
        )
        comparison_identity = self._comparison_identity()

        report = build_evaluation_report(
            evaluations,
            selections=tuple(self.selections.values()),
            campaign={
                "run_id": self.identity.run_id,
                "attempt_id": self.identity.attempt_id,
                "method_fingerprint": self.identity.method_fingerprint,
                "deployment_id": self.identity.deployment_id,
                "frozen_manifest_sha256": self.frozen_manifest_sha256,
                "selection_digest": selection_digest(self.selections),
                "query_manifest_sha256": query_manifest_sha256(self.selections),
            },
            extra={
                "jobs": snapshot_value(snapshot),
                "worker_result": snapshot_value(jobs),
                "add": self._collect_add_metrics(),
                "reuse": self._collect_reuse_metrics(),
                "query_costs": self._collect_query_cost_metrics(),
                "comparison": comparison_identity,
            },
        )
        written = write_evaluation_report(report, self.experiment_root)
        self._release_readonly_references(readonly_references)
        comparison_cutoffs = self._comparison_cutoffs()
        complete = (
            snapshot.terminal
            and snapshot.failed == 0
            and snapshot.blocked == 0
            and snapshot.cancelled == 0
            and len(evaluations) == sum(
                len(bundle.queries) for bundle in self.selections.values()
            ) * len(comparison_cutoffs)
            and all(item.status == "succeeded" for item in evaluations)
        )
        self.run_store.set_run_status(
            self.identity.run_id, "completed" if complete else "failed"
        )
        _atomic_write_json(
            self.experiment_root / "runtime/canonical-launcher.json",
            {
                "schema_version": 1,
                "run_id": self.identity.run_id,
                "status": "completed" if complete else "failed",
                "jobs": snapshot_value(snapshot),
                "worker_result": snapshot_value(jobs),
                "report_json": written["json_path"],
                "report_markdown": written["markdown_path"],
                "finished_at": _now(),
            },
        )
        if complete:
            (self.experiment_root / "EXPERIMENT_COMPLETE").write_text(
                _now() + "\n", encoding="utf-8"
            )
        else:
            (self.experiment_root / "EXPERIMENT_FAILED").write_text(
                _now() + "\n", encoding="utf-8"
            )
        return CanonicalRunResult(
            jobs=jobs,
            snapshot=snapshot,
            report_json=str(written["json_path"]),
            report_markdown=str(written["markdown_path"]),
            complete=complete,
        )

    @staticmethod
    def _comparison_identity() -> Mapping[str, Any]:
        sut_path = os.environ.get("CANONICAL_SUT_CONFIG", "").strip()
        evaluator_path = os.environ.get(
            "CANONICAL_EVALUATOR_CONFIG", ""
        ).strip()
        if not sut_path and not evaluator_path:
            return {}
        if not sut_path or not evaluator_path:
            raise CanonicalLauncherError(
                "SUT and evaluator config must be passed together"
            )
        from .sut_config import load_evaluator_config, load_sut_config

        sut = load_sut_config(sut_path)
        evaluator = load_evaluator_config(evaluator_path)
        return {
            "sut": {
                "spec": asdict(sut.spec),
                "config_sha256": _sha256_file(Path(sut_path)),
            },
            "evaluator": {
                "profile_id": evaluator.profile_id,
                "top_ns": list(evaluator.top_ns),
                "retrieval_input": evaluator.retrieval_input,
                "context_tokenizer": evaluator.context_tokenizer,
                "answer_model": evaluator.answer_model,
                "judge_model": evaluator.judge_model,
                "config_sha256": _sha256_file(Path(evaluator_path)),
            },
        }

    def _release_readonly_references(
        self, references: Sequence[tuple[str, str, str]]
    ) -> None:
        for memory_store_id, run_id, purpose in references:
            self.run_store.add_memory_store_reference(
                memory_store_id,
                run_id,
                purpose,
                active=False,
            )

    @staticmethod
    def _comparison_cutoffs() -> tuple[int, ...]:
        path = os.environ.get("CANONICAL_EVALUATOR_CONFIG", "").strip()
        if not path:
            return CANONICAL_CUTOFFS
        from .sut_config import load_evaluator_config

        return load_evaluator_config(path).top_ns

    def _execute_job(self, job: EvaluationJob) -> HistoryQueryWorkerOutcome:
        if self.artifacts is None:
            raise RuntimeError("canonical launcher is not prepared")
        job_file = self.experiment_root / "runtime/jobs" / f"{job.job_id}.json"
        _atomic_write_json(
            job_file,
            {
                "schema_version": 1,
                "job": snapshot_value(job),
            },
        )
        output_dir = (
            self.experiment_root
            / "canonical-worker"
            / job.kind
            / job.job_id
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        history_path = self.artifacts.history_paths[job.history_id]
        command = [
            *self.job_worker_command,
            job.kind,
            "--job-file",
            str(job_file),
            "--history-artifact",
            str(self.artifact_store.root / history_path),
            "--output-dir",
            str(output_dir),
            "--artifact-root",
            str(self.artifact_store.root),
            "--memory-config",
            os.environ["CANONICAL_MEMORY_CONFIG"],
            "--run-store",
            str(self.run_store.database_path),
            "--run-id",
            self.identity.run_id,
            "--method-fingerprint",
            self.identity.method_fingerprint,
            "--attempt",
            str(job.lease_epoch),
        ]
        if job.kind == "query_eval":
            command.extend(
                [
                    "--query-artifact",
                    str(
                        self.artifact_store.root
                        / self.artifacts.query_paths[job.query_id]
                    ),
                ]
            )
        if self.reuse_result_root:
            command.extend(
                [
                    "--reuse-result-root",
                    self.reuse_result_root,
                    "--reuse-run-id",
                    self.reuse_run_id,
                ]
            )
        if os.environ.get("CANONICAL_SUT_CONFIG"):
            command.extend(
                ["--sut-config", os.environ["CANONICAL_SUT_CONFIG"]]
            )
        if os.environ.get("CANONICAL_EVALUATOR_CONFIG"):
            command.extend(
                [
                    "--evaluator-config",
                    os.environ["CANONICAL_EVALUATOR_CONFIG"],
                ]
            )
        namespace_run_id = (
            self._reused_snapshot.source_run_id
            if self._reused_snapshot is not None
            else self.identity.run_id
        )
        env = os.environ.copy()
        env.update(
            self._job_environment(
                run_id=namespace_run_id,
                history_id=job.history_id,
                sample_id=self.artifacts.history_sample_ids[job.history_id],
                attempt=job.lease_epoch,
            )
        )
        env["LME_CLIENT_API_AUDIT_PATH"] = str(output_dir / "api_audit.jsonl")
        if self._reused_snapshot is not None and job.kind == "query_eval":
            self._ensure_reused_history_loaded(job.history_id, env)
        storage_key = hashlib.sha256(env["ES_FULLTEXT_INDEX"].encode()).hexdigest()
        component_root = self.experiment_root / "runtime" / "component-stores" / storage_key
        component_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        env["MINI8_COMPONENT_STORE_ROOT"] = str(component_root)
        if os.environ.get("MINI8_VIDEO_TEXT_MODEL"):
            scope = json.loads((self.artifact_store.root / history_path).read_bytes())["runtime_scope"]
            env.update(MINI8_MEDIA_ORG=scope["org"], MINI8_MEDIA_USER=scope["user"])
        timeout = float(os.getenv("CANONICAL_JOB_TIMEOUT_SECONDS", "43200"))
        with (output_dir / "worker.log").open("w", encoding="utf-8") as log:
            try:
                runtime = self.worker_runtime(job, env, self.artifact_store.root / history_path) if self.worker_runtime else nullcontext()
                with runtime:
                    completed = subprocess.run(
                        command, cwd=self.experiment_root, env=env, stdout=log,
                        stderr=subprocess.STDOUT, timeout=timeout, check=False,
                    )
            except subprocess.TimeoutExpired:
                _atomic_write_json(
                    output_dir / "outcome.json",
                    {
                        "status": "failed",
                        "failure_class": "job_timeout",
                    },
                )
                return HistoryQueryWorkerOutcome("failed")
        if completed.returncode == 0:
            return HistoryQueryWorkerOutcome("succeeded")
        outcome_file = output_dir / "outcome.json"
        if outcome_file.is_file():
            payload = json.loads(outcome_file.read_text(encoding="utf-8"))
            status = str(payload.get("status", "failed"))
            if status == "blocked":
                return HistoryQueryWorkerOutcome("blocked")
        return HistoryQueryWorkerOutcome("failed")

    def _ensure_reused_history_loaded(
        self, history_id: str, env: Mapping[str, str]
    ) -> None:
        with self._load_lock:
            if history_id in self._loaded_reused_histories:
                return
            self._milvus_releaser.ensure_loaded(
                env.get("MEM2_MILVUS_URI", ""),
                (
                    env.get("MEM2_MILVUS_COLLECTION", ""),
                    env.get("MEM2_MILVUS_COLLECTION_L0", ""),
                    env.get("MEM2_MILVUS_COLLECTION_L1", ""),
                ),
            )
            self._loaded_reused_histories.add(history_id)

    def _maybe_release_settled_history(
        self, job: EvaluationJob, _status: str
    ) -> None:
        if (
            self.artifacts is None
            or self.reuse_result_root
            or not _release_milvus_enabled()
        ):
            return
        if not self.scheduler.is_history_settled(job.history_id):
            return
        with self._release_lock:
            if job.history_id in self._released_histories:
                return
            self._released_histories.add(job.history_id)
        namespace_run_id = (
            self._reused_snapshot.source_run_id
            if self._reused_snapshot is not None
            else self.identity.run_id
        )
        env = self._job_environment(
            run_id=namespace_run_id,
            history_id=job.history_id,
            sample_id=self.artifacts.history_sample_ids[job.history_id],
            attempt=job.lease_epoch,
        )
        self._milvus_releaser.release(
            env.get("MEM2_MILVUS_URI", ""),
            (
                env.get("MEM2_MILVUS_COLLECTION", ""),
                env.get("MEM2_MILVUS_COLLECTION_L0", ""),
                env.get("MEM2_MILVUS_COLLECTION_L1", ""),
            ),
        )

    @staticmethod
    def _job_environment(
        *,
        run_id: str,
        history_id: str,
        sample_id: int,
        attempt: int,
    ) -> dict[str, str]:
        digest = hashlib.sha256(history_id.encode("utf-8")).hexdigest()
        run_digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        name = f"canon_{run_digest[:10]}_{digest[:10]}"
        redis_host = os.getenv("REDIS_HOST", "").strip() or "127.0.0.1"
        redis_port = os.getenv("REDIS_PORT", "6379")
        es_hosts = os.getenv("ES_HOSTS", "").strip() or os.getenv("ES_URL", "").strip()
        milvus_uri = (
            os.getenv("MILVUS_LOW", "")
            if int(digest[:2], 16) % 2 == 0
            else os.getenv("MILVUS_HIGH", "")
        )
        environment = {
            "REDIS_URL": f"redis://{redis_host}:{redis_port}/{int(digest[2:4], 16) % 16}",
            "ES_HOSTS": es_hosts,
            "ES_URL": es_hosts,
            "ES_FULLTEXT_INDEX": f"{name}_l2",
            "ES_FULLTEXT_INDEX_L0": f"{name}_l0",
            "ES_FULLTEXT_INDEX_L1": f"{name}_l1",
            "MEM2_MILVUS_URI": milvus_uri,
            "MEM2_MILVUS_COLLECTION": f"{name}_l2",
            "MEM2_MILVUS_COLLECTION_L0": f"{name}_l0",
            "MEM2_MILVUS_COLLECTION_L1": f"{name}_l1",
            "LME_AUDIT_SAMPLE": f"h{sample_id:05d}/{attempt}",
            "CANONICAL_SAMPLE_ID": str(sample_id),
            "CANONICAL_HISTORY_ID": history_id,
        }
        if os.getenv("MINI8_SDK_PROFILE") == "1":
            from urllib.parse import urlsplit
            redis_base = urlsplit(os.environ["MINI8_SDK_REDIS"])
            database = redis_base.path.strip("/") or str(int(digest[2:4], 16) % 16)
            environment["REDIS_URL"] = f"{redis_base.scheme}://{redis_base.netloc}/{database}"
            for key in ("ES_FULLTEXT_INDEX", "ES_FULLTEXT_INDEX_L0", "ES_FULLTEXT_INDEX_L1",
                        "MEM2_MILVUS_COLLECTION", "MEM2_MILVUS_COLLECTION_L0"):
                prefix = os.getenv("MINI8_PREFIX_" + key)
                if prefix:
                    environment[key] = prefix + "_" + environment[key]
        return environment

    def _collect_evaluations(self) -> list[QueryEvaluation]:
        comparison_cutoffs = self._comparison_cutoffs()
        queries = {
            query.query_id: (bundle, query)
            for bundle in self.selections.values()
            for query in bundle.queries
        }
        evaluations: list[QueryEvaluation] = []
        for job in self.scheduler.jobs():
            if job.kind != "query_eval":
                continue
            bundle, query = queries[job.query_id]
            result_path = query_result_path(query.query_id)
            target = self.artifact_store.root / result_path
            rows: Mapping[str, Any] = {}
            if target.is_file():
                payload = json.loads(target.read_text(encoding="utf-8"))
                if payload.get("schema_version") == 4 and isinstance(
                    payload.get("cutoffs"), Mapping
                ):
                    rows = payload["cutoffs"]
            parsed_cutoffs: set[int] = set()
            for cutoff in comparison_cutoffs:
                row = rows.get(str(cutoff))
                if not isinstance(row, Mapping):
                    continue
                raw_evaluation = row.get("evaluation")
                if not isinstance(raw_evaluation, Mapping):
                    continue
                evaluation = _evaluation_from_mapping(raw_evaluation)
                if (
                    evaluation.query_id != query.query_id
                    or evaluation.top_k != cutoff
                ):
                    raise ValueError(
                        f"query result identity mismatch for {query.query_id} top{cutoff}"
                    )
                evaluations.append(evaluation)
                parsed_cutoffs.add(cutoff)
            status = (
                "blocked"
                if job.status == "blocked"
                else "failed"
            )
            evaluations.extend(
                QueryEvaluation(
                    query_id=query.query_id,
                    source_id=bundle.source_id,
                    history_id=query.history_id,
                    canonical_family=query.canonical_family,
                    raw_family=query.raw_family,
                    protocol_id="unresolved",
                    context_profile_id=bundle.context_profile.profile_id,
                    feature_arm=os.getenv("CANONICAL_FEATURE_ARM", "baseline"),
                    top_k=cutoff,
                    status=status,
                    retrieval_status="failed",
                    qa_status="unavailable",
                    relevant_event_ids=query.evidence_event_ids,
                    gold_session_ids=query.answer_session_ids,
                )
                for cutoff in comparison_cutoffs
                if cutoff not in parsed_cutoffs
            )
        return sorted(evaluations, key=lambda item: (item.query_id, item.top_k))

    def _collect_add_metrics(self) -> dict[str, Any]:
        from ..metrics.evaluation_report import _distribution

        by_source: dict[str, list[Mapping[str, Any]]] = {}
        for job in self.scheduler.jobs():
            if job.kind != "history_build":
                continue
            path = (self.experiment_root / "canonical-worker" / job.kind
                    / job.job_id / "add_metrics.json")
            if not path.is_file():
                by_source.setdefault(
                    next(
                        bundle.source_id
                        for bundle in self.selections.values()
                        if bundle.histories
                        and any(
                            history.history_id == job.history_id
                            for history in bundle.histories
                        )
                    ),
                    [],
                ).append(
                    {
                        "history_id": job.history_id,
                        "status": job.status,
                        "wall_ms": None,
                        "turns": [],
                        "usage": {},
                    }
                )
                continue
            row = json.loads(path.read_text(encoding="utf-8"))
            row = {**row, "job_status": job.status}
            by_source.setdefault(row["source_id"], []).append(row)
        result = {}
        for source_id, histories in by_source.items():
            turns = [turn for history in histories for turn in history["turns"]]
            times = [
                float(turn["wall_ms"])
                for turn in turns
                if turn.get("wall_ms") is not None
            ]
            result[source_id] = {
                "history_count": len(histories),
                "turn_count": len(turns),
                "status_counts": dict(
                    sorted(
                        Counter(
                            row.get("job_status", row.get("status", "unknown"))
                            for row in histories
                        ).items()
                    )
                ),
                "turn_total_wall_ms": sum(times),
                "turn_wall_ms": _distribution(times),
                "history_wall_ms": _distribution(
                    [
                        float(row["wall_ms"])
                        for row in histories
                        if row.get("wall_ms") is not None
                    ]
                ),
                "usage": sum_add_usage(histories),
                "deferred_build_wall_ms": _distribution([
                    float(row["deferred_build_wall_ms"])
                    for row in histories if row.get("deferred_build_wall_ms") is not None
                ]),
            }
        return result

    def _collect_reuse_metrics(self) -> dict[str, Any]:
        from ..metrics.evaluation_report import _distribution

        rows: list[Mapping[str, Any]] = []
        missing: list[str] = []
        for job in self.scheduler.jobs():
            if job.kind != "history_build" or job.status != "succeeded":
                continue
            path = (
                self.experiment_root
                / "canonical-worker"
                / job.kind
                / job.job_id
                / "add_metrics.json"
            )
            if not path.is_file():
                missing.append(job.history_id)
                continue
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("status") == "reused":
                rows.append(payload)
            elif self.reuse_result_root:
                raise CanonicalLauncherError(
                    f"reused history {job.history_id} did not record reuse metrics"
                )
        if not rows and not missing:
            return {}

        by_source: dict[str, list[Mapping[str, Any]]] = {}
        inherited_walls: dict[str, list[float]] = {}
        inherited_turns: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            source_id = str(row["source_id"])
            inherited = row.get("inherited_source")
            if not isinstance(inherited, Mapping):
                raise CanonicalLauncherError(
                    f"reused history {row.get('history_id')} lacks inherited add metrics"
                )
            by_source.setdefault(source_id, []).append(row)
            inherited_walls.setdefault(source_id, []).append(
                float(inherited["wall_ms"])
            )
            inherited_turns.setdefault(source_id, []).extend(
                inherited.get("turns", ())
            )
        return {
            "reused_history_count": len(rows),
            "missing_reuse_metrics": sorted(missing),
            "by_source": {
                source_id: {
                    "history_count": len(source_rows),
                    "inherited_history_wall_ms": _distribution(
                        inherited_walls[source_id]
                    ),
                    "inherited_usage": sum_add_usage(
                        inherited_turns[source_id]
                    ),
                }
                for source_id, source_rows in sorted(by_source.items())
            },
        }

    def _collect_query_cost_metrics(self) -> dict[str, Any]:
        from ..metrics.evaluation_report import _distribution

        queries = [
            job
            for job in self.scheduler.jobs()
            if job.kind == "query_eval"
        ]
        by_stage: dict[str, list[Mapping[str, Any]]] = {}
        observed = 0
        missing: list[str] = []
        for job in queries:
            target = (
                self.artifact_store.root
                / query_result_path(job.query_id)
            )
            if not target.is_file():
                missing.append(job.query_id)
                continue
            payload = json.loads(target.read_text(encoding="utf-8"))
            cutoffs = payload.get("cutoffs", {})
            if not isinstance(cutoffs, Mapping):
                missing.append(job.query_id)
                continue
            query_observed = False
            for row in cutoffs.values():
                if not isinstance(row, Mapping):
                    continue
                cost = row.get("cost")
                if not isinstance(cost, Mapping):
                    continue
                stages = cost.get("by_stage")
                if not isinstance(stages, Mapping):
                    continue
                for stage, values in stages.items():
                    if isinstance(values, Mapping):
                        by_stage.setdefault(str(stage), []).append(values)
                        query_observed = True
            if query_observed:
                observed += 1
            else:
                missing.append(job.query_id)

        def total(name: str, values: list[Mapping[str, Any]]) -> int:
            return sum(
                int(value.get(name, 0))
                for value in values
                if type(value.get(name, 0)) is int
            )

        result: dict[str, Any] = {
            "observed_query_count": observed,
            "missing_query_count": len(missing),
            "missing_query_ids": sorted(missing),
            "by_stage": {},
        }
        for stage, values in sorted(by_stage.items()):
            result["by_stage"][stage] = {
                "attempts": total("attempts", values),
                "failures": total("failures", values),
                "missing_usage": total("missing_usage", values),
                "prompt_tokens": total("prompt_tokens", values),
                "completion_tokens": total("completion_tokens", values),
                "total_tokens": total("total_tokens", values),
                "upstream_prompt_tokens": total(
                    "upstream_prompt_tokens", values
                ),
                "upstream_completion_tokens": total(
                    "upstream_completion_tokens", values
                ),
                "upstream_total_tokens": total(
                    "upstream_total_tokens", values
                ),
                "upstream_requests": total("upstream_requests", values),
                "latency_ms": _distribution(
                    [
                        float(value["latency_ms_sum"])
                        for value in values
                        if isinstance(value.get("latency_ms_sum"), (int, float))
                    ]
                ),
                "upstream_latency_ms": _distribution(
                    [
                        float(value["upstream_latency_ms_sum"])
                        for value in values
                        if int(value.get("upstream_latency_count", 0)) > 0
                        and isinstance(
                            value.get("upstream_latency_ms_sum"), (int, float)
                        )
                    ]
                ),
            }
        return result


def _evaluation_from_mapping(payload: Mapping[str, Any]) -> QueryEvaluation:
    return QueryEvaluation(
        query_id=str(payload["query_id"]),
        source_id=str(payload["source_id"]),
        history_id=str(payload["history_id"]),
        canonical_family=TaskFamily(str(payload["canonical_family"])),
        raw_family=str(payload["raw_family"]),
        protocol_id=str(payload["protocol_id"]),
        context_profile_id=str(payload["context_profile_id"]),
        feature_arm=str(payload["feature_arm"]),
        top_k=int(payload["top_k"]),
        status=str(payload["status"]),
        retrieval_status=payload.get("retrieval_status"),
        qa_status=payload.get("qa_status"),
        provenance_status=str(
            payload.get("provenance_status", "supported")
        ),
        usage_observed=bool(payload.get("usage_observed", False)),
        ranked_event_ids=tuple(str(item) for item in payload.get("ranked_event_ids", ())),
        relevant_event_ids=tuple(
            str(item) for item in payload.get("relevant_event_ids", ())
        ),
        returned_session_ids=tuple(
            tuple(str(value) for value in row)
            for row in payload.get("returned_session_ids", ())
        ),
        gold_session_ids=tuple(
            str(item) for item in payload.get("gold_session_ids", ())
        ),
        events_by_item=(
            tuple(map(tuple, payload["events_by_item"]))
            if payload.get("events_by_item") is not None else None
        ),
        sessions_by_item=(
            tuple(map(tuple, payload["sessions_by_item"]))
            if payload.get("sessions_by_item") is not None else None
        ),
        answer_score=payload.get("answer_score"),
        judge_score=payload.get("judge_score"),
        judge_passed=payload.get("judge_passed"),
        primary_metric_name=str(payload.get("primary_metric_name", "")),
        primary_metric_value=payload.get("primary_metric_value"),
        cache_status=str(payload.get("cache_status", "unknown")),
        prompt_tokens=int(payload.get("prompt_tokens", 0)),
        completion_tokens=int(payload.get("completion_tokens", 0)),
        upstream_requests=int(payload.get("upstream_requests", 0)),
        latency_ms=payload.get("latency_ms"),
        upstream_latency_ms=payload.get("upstream_latency_ms"),
        metrics=dict(payload.get("metrics", {})),
    )


__all__ = [
    "CanonicalArtifacts",
    "CanonicalLauncher",
    "CanonicalLauncherError",
    "CanonicalPreparation",
    "CanonicalRunIdentity",
    "CanonicalRunResult",
    "CanonicalSourcePaths",
    "build_daily_source_registry",
    "canonical_run_identity_from_payload",
    "history_build_path",
    "history_query_index_path",
    "load_selection_index",
    "materialize_daily_selection",
    "query_manifest_sha256",
    "query_result_path",
    "retrieval_snapshot_path",
    "selection_digest",
    "selection_index_path",
    "validate_frozen_selection",
]
