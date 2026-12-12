"""Canonical run identity, source registry, selection manifests, and artifact paths."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mem_eval.common.contracts.benchmark import (
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.contracts.specs import ArtifactRef
from mem_eval.common.hashing import sha256_file
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.sut.observer import snapshot_value

if TYPE_CHECKING:
    from mem_eval.benchmark.registry import DatasetSource, SourceRegistry


class CanonicalLauncherError(RuntimeError):
    """Canonical run preparation or execution failed."""


DAILY_V1_SOURCE_VERSIONS: dict[str, str] = {
    "beam": "b2da22eac88bb0874c64665f13457eb99835774a",
    "locomo_refined": "887091190789e8d6760e70b9edd696539923dc4f",
    "personamem": "d29d91d016add354e459dfeb0d24af08bc402e2a",
}


@dataclass(frozen=True)
class CanonicalRunIdentity:
    """Immutable run, attempt, method, and deployment identity."""

    run_id: str
    attempt_id: str
    method_fingerprint: str
    deployment_id: str

    def __post_init__(self) -> None:
        if not all((self.run_id, self.attempt_id, self.method_fingerprint, self.deployment_id)):
            raise ValueError("canonical run identity fields are required")


@dataclass(frozen=True)
class CanonicalSourcePaths:
    """Filesystem locations for canonical benchmark source inputs."""

    longmemeval_data: Path | None
    locomo_questions: Path | None
    locomo_conversations: Path | None
    personamem_root: Path | None
    beam_parquet: Path | None
    daily_v1_catalog_root: Path | None = None


@dataclass(frozen=True)
class DailySourceRegistryOptions:
    """LongMemEval ingestion knobs when constructing the daily source registry."""

    longmemeval_top_k: int = 200
    longmemeval_answer_cutoffs: tuple[int, ...] = (50, 200)
    longmemeval_dialogue_turn_max_chars: int = 4096
    longmemeval_granularity: Literal["turn", "dialogue_turn", "session"] = "turn"


@dataclass(frozen=True)
class CanonicalArtifacts:
    """Materialized relative artifact paths and history sample indices."""

    selection_path: str
    history_paths: Mapping[str, str]
    query_paths: Mapping[str, str]
    history_sample_ids: Mapping[str, int]


def canonical_run_identity_from_payload(
    payload: Mapping[str, Any],
    *,
    run_id: str,
    attempt_id: str,
    selection_manifest_sha256: str,
) -> CanonicalRunIdentity:
    """Build and validate a ``CanonicalRunIdentity`` bound to a selection manifest."""
    try:
        method_fp = str(payload["method_fingerprint"])
        deployment_id = str(payload["runtime_deployment_id"])
        binding = str(
            payload["method_manifest"]["protocol"]["parameters"]["sample_selection_sha256"]
        )
    except (KeyError, TypeError) as exc:
        raise CanonicalLauncherError("identity cannot bind canonical selection identity") from exc
    if binding != selection_manifest_sha256:
        raise CanonicalLauncherError(
            "identity sample selection does not match canonical selection manifest"
        )
    return CanonicalRunIdentity(
        run_id=run_id,
        attempt_id=attempt_id,
        method_fingerprint=method_fp,
        deployment_id=deployment_id,
    )


def _canonical_hashed_path(subdir: str, key: str, value: str, suffix: str = ".json") -> str:
    digest = canonical_sha256({"schema_version": 1, key: value})
    return f"canonical/{subdir}/{digest}{suffix}"


def history_artifact_path(history_id: str) -> str:
    return _canonical_hashed_path("histories", "history_id", history_id)


def query_artifact_path(query_id: str) -> str:
    return _canonical_hashed_path("queries", "query_id", query_id)


def history_build_path(history_id: str) -> str:
    return _canonical_hashed_path("history-builds", "history_id", history_id)


def history_query_index_path(history_id: str) -> str:
    return _canonical_hashed_path("history-query-indexes", "history_id", history_id)


def query_result_path(query_id: str) -> str:
    return _canonical_hashed_path("query-results", "query_id", query_id)


def retrieval_snapshot_path(query_id: str, top_n: int) -> str:
    return _canonical_hashed_path("retrievals", "query_id", query_id, f"-top{int(top_n)}.json")


def selection_index_path() -> str:
    return "canonical/selection.json"


def source_queries(selections: Mapping[str, SelectedBenchmarkBundle]) -> list[dict[str, Any]]:
    """Return canonically ordered query manifest rows across all selected sources."""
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
    """Compute the deterministic digest across all selected benchmark bundles."""
    return canonical_sha256(
        {src: canonical_sha256(bundle) for src, bundle in sorted(selections.items())}
    )


def query_manifest_sha256(selections: Mapping[str, SelectedBenchmarkBundle]) -> str:
    """Compute the deterministic SHA-256 over the ordered query manifest."""
    return canonical_sha256(source_queries(selections))


def _require_equal(actual: str, expected: object, name: str) -> None:
    if actual != str(expected):
        raise CanonicalLauncherError(
            f"frozen selection {name} mismatch: expected {expected!s}, got {actual}"
        )


def _require_path(path: Path | None, message: str) -> Path:
    if path is None:
        raise CanonicalLauncherError(message)
    return path


def validate_frozen_selection(
    selections: Mapping[str, SelectedBenchmarkBundle],
    manifest: Mapping[str, Any],
) -> None:
    """Fail closed if materialized selections diverge from the frozen manifest."""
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
        entry = raw_sources.get(source_id)
        if not isinstance(entry, Mapping):
            raise CanonicalLauncherError(f"frozen selection is missing source {source_id}")
        checks = (
            (canonical_sha256(bundle), entry.get("bundle_sha256"), "bundle_sha256"),
            (str(len(bundle.histories)), entry.get("history_count"), "history_count"),
            (str(len(bundle.queries)), entry.get("query_count"), "query_count"),
        )
        for actual, expected, field_name in checks:
            _require_equal(actual, expected, f"{source_id}.{field_name}")


def history_from_mapping(payload: Mapping[str, Any]) -> HistoryCase:
    """Deserialize a ``HistoryCase`` from its JSON mapping representation."""
    events = tuple(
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
    )
    return HistoryCase(
        history_id=str(payload["history_id"]),
        dataset_id=str(payload["dataset_id"]),
        source_version=str(payload["source_version"]),
        context_profile_id=str(payload["context_profile_id"]),
        scope_org=str(payload["scope_org"]),
        scope_user=str(payload["scope_user"]),
        events=events,
        metadata=dict(payload.get("metadata", {})),
    )


def query_from_mapping(payload: Mapping[str, Any]) -> QueryCase:
    """Deserialize a ``QueryCase`` from its JSON mapping representation."""
    evaluation = payload.get("evaluation")
    if not isinstance(evaluation, Mapping):
        raise ValueError("query artifact requires evaluation object")
    try:
        qa_prompt_profile_id = str(evaluation["qa_prompt_profile_id"])
    except KeyError as exc:
        raise ValueError("query artifact requires evaluation.qa_prompt_profile_id") from exc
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
            reference_answers=tuple(str(item) for item in evaluation.get("reference_answers", ())),
            rubric_items=tuple(str(item) for item in evaluation.get("rubric_items", ())),
            answer_options=tuple(str(item) for item in evaluation.get("answer_options", ())),
            metadata=dict(evaluation.get("metadata", {})),
        ),
        evidence_event_ids=tuple(str(item) for item in payload.get("evidence_event_ids", ())),
        answer_session_ids=tuple(str(item) for item in payload.get("answer_session_ids", ())),
        tags=dict(payload.get("tags", {})),
        metadata=dict(payload.get("metadata", {})),
    )


def load_selection_index(artifact_store: ArtifactStore, ref: ArtifactRef) -> CanonicalArtifacts:
    """Read and validate the frozen canonical selection index artifact."""
    payload = artifact_store.read_json(ref)
    if not isinstance(payload, Mapping) or payload.get("schema_version") != 1:
        raise CanonicalLauncherError("canonical selection index is invalid")
    return CanonicalArtifacts(
        selection_path=ref.path,
        history_paths={str(k): str(v) for k, v in payload["history_paths"].items()},
        query_paths={str(k): str(v) for k, v in payload["query_paths"].items()},
        history_sample_ids={str(k): int(v) for k, v in payload["history_sample_ids"].items()},
    )


def _build_longmemeval_source(
    paths: CanonicalSourcePaths,
    raw_inputs: Mapping[str, Any],
    opts: DailySourceRegistryOptions,
) -> DatasetSource:
    from mem_eval.benchmark.adapters.longmemeval import LongMemEvalDataset, LongMemEvalOptions
    from mem_eval.benchmark.sources.longmemeval import LongMemEvalSource
    from mem_eval.benchmark.task_family import DEFAULT_TASK_FAMILY_MAP

    path = _require_path(paths.longmemeval_data, "LongMemEval source requires --longmemeval-data")
    long_hash = raw_inputs["longmemeval"]["longmemeval_s_cleaned_sha256"]
    _require_equal(sha256_file(path), long_hash, "longmemeval data hash")
    dataset = LongMemEvalDataset(
        path=str(path),
        options=LongMemEvalOptions(
            samples=None,
            granularity=opts.longmemeval_granularity,
            top_k=opts.longmemeval_top_k,
            answer_cutoff=opts.longmemeval_answer_cutoffs[0],
            answer_cutoffs=opts.longmemeval_answer_cutoffs,
            dialogue_turn_max_chars=opts.longmemeval_dialogue_turn_max_chars,
        ),
    )
    return LongMemEvalSource(
        source_version=long_hash,
        datasets={"longmemeval_s": dataset},
        family_map=DEFAULT_TASK_FAMILY_MAP,
    )


def _build_locomo_source(
    paths: CanonicalSourcePaths, raw_inputs: Mapping[str, Any]
) -> DatasetSource:
    from mem_eval.benchmark.sources.locomo_refined import LoCoMoRefinedSource
    from mem_eval.benchmark.task_family import DEFAULT_TASK_FAMILY_MAP

    expected = raw_inputs["locomo_refined"]
    questions = _require_path(paths.locomo_questions, "LoCoMo requires questions_sha256")
    convs = _require_path(paths.locomo_conversations, "LoCoMo requires conversations_sha256")
    _require_equal(sha256_file(questions), expected["questions_sha256"], "questions_sha256")
    _require_equal(sha256_file(convs), expected["conversations_sha256"], "conversations_sha256")
    return LoCoMoRefinedSource(
        source_version=DAILY_V1_SOURCE_VERSIONS["locomo_refined"],
        questions_path=questions,
        conversations_path=convs,
        family_map=DEFAULT_TASK_FAMILY_MAP,
    )


def _build_beam_source(paths: CanonicalSourcePaths, raw_inputs: Mapping[str, Any]) -> DatasetSource:
    from mem_eval.benchmark.sources.beam import BEAMSource
    from mem_eval.benchmark.task_family import DEFAULT_TASK_FAMILY_MAP

    parquet = _require_path(paths.beam_parquet, "BEAM source requires --beam-parquet")
    _require_equal(
        sha256_file(parquet), raw_inputs["beam"]["100k_parquet_sha256"], "BEAM parquet hash"
    )
    return BEAMSource.from_parquet(
        source_version=DAILY_V1_SOURCE_VERSIONS["beam"],
        paths_by_profile={"100k": parquet},
        family_map=DEFAULT_TASK_FAMILY_MAP,
    )


def _build_catalog_source(
    src_id: str, paths: CanonicalSourcePaths, raw_inputs: Mapping[str, Any]
) -> DatasetSource:
    from mem_eval.benchmark.sources.daily_v1_catalog import DailyV1CatalogSource

    cat_root = _require_path(
        paths.daily_v1_catalog_root, f"{src_id} source requires --daily-v1-catalog"
    )
    raw_entry = raw_inputs.get(src_id)
    src_version = f"{src_id}-daily-v1"
    if isinstance(raw_entry, Mapping):
        for key, filename, label in (
            ("manifest_sha256", "daily-v1-manifest.json", "manifest"),
            ("query_details_sha256", "daily-v1-query-details.jsonl", "query details"),
        ):
            expected = raw_entry.get(key)
            if expected:
                _require_equal(
                    sha256_file(cat_root / filename),
                    str(expected),
                    f"{src_id} daily-v1 {label} hash",
                )
        src_version = str(
            raw_entry.get("query_details_sha256") or raw_entry.get("manifest_sha256") or src_version
        )
    return DailyV1CatalogSource(source_id=src_id, catalog_root=cat_root, source_version=src_version)


def build_daily_source_registry(
    paths: CanonicalSourcePaths,
    raw_inputs: Mapping[str, Any],
    *,
    options: DailySourceRegistryOptions | None = None,
    longmemeval_granularity: Literal["turn", "dialogue_turn", "session"] | None = None,
) -> SourceRegistry:
    """Register all verified daily benchmark sources with pinned SHA-256 input checks."""
    from mem_eval.benchmark.registry import SourceRegistry
    from mem_eval.benchmark.sources.daily_v1_catalog import CATALOG_EXTENDED_SOURCES
    from mem_eval.benchmark.sources.personamem import PersonaMemSource
    from mem_eval.benchmark.task_family import DEFAULT_TASK_FAMILY_MAP

    opts = options if options is not None else DailySourceRegistryOptions()
    if longmemeval_granularity is not None:
        opts = replace(opts, longmemeval_granularity=longmemeval_granularity)
    registry = SourceRegistry()
    registry.register("longmemeval", lambda: _build_longmemeval_source(paths, raw_inputs, opts))
    registry.register("locomo_refined", lambda: _build_locomo_source(paths, raw_inputs))
    registry.register(
        "personamem",
        lambda: PersonaMemSource(
            source_version=DAILY_V1_SOURCE_VERSIONS["personamem"],
            dataset_root=_require_path(
                paths.personamem_root, "PersonaMem source requires --personamem-root"
            ),
            family_map=DEFAULT_TASK_FAMILY_MAP,
        ),
    )
    registry.register("beam", lambda: _build_beam_source(paths, raw_inputs))
    for ext_src in sorted(CATALOG_EXTENDED_SOURCES):
        registry.register(
            ext_src, lambda sid=ext_src: _build_catalog_source(sid, paths, raw_inputs)
        )
    return registry


def materialize_daily_selection(
    *,
    sampling_config: Mapping[str, Any],
    source_registry: SourceRegistry,
    frozen_manifest: Mapping[str, Any],
) -> dict[str, SelectedBenchmarkBundle]:
    """Materialize a sampling config and validate it against a frozen manifest."""
    from mem_eval.benchmark.registry import materialize_sampling_config

    selections = materialize_sampling_config(
        sampling_config, source_registry, selection_key=frozen_manifest.get("selection_key")
    )
    validate_frozen_selection(selections, frozen_manifest)
    return selections


def _is_eligible_smoke_query(
    query: QueryCase,
    history: HistoryCase,
    event_by_id: Mapping[str, HistoryEvent],
    history_events: int,
    query_id: str | None,
) -> bool:
    if query_id is not None and query.query_id != query_id:
        return False
    evidence_count = len(query.evidence_event_ids)
    if (
        evidence_count <= 0
        or evidence_count > history_events
        or len(history.events) < history_events
    ):
        return False
    return all(eid in event_by_id for eid in query.evidence_event_ids)


def _pick_smoke_bundle(
    bundle: SelectedBenchmarkBundle,
    history: HistoryCase,
    history_events: int,
    queries: int,
    query_id: str | None,
) -> SelectedBenchmarkBundle | None:
    h_queries = sorted(
        (q for q in bundle.queries if q.history_id == history.history_id),
        key=lambda item: item.query_id,
    )
    event_by_id = {event.event_id: event for event in history.events}
    chosen = next(
        (
            q
            for q in h_queries
            if _is_eligible_smoke_query(q, history, event_by_id, history_events, query_id)
        ),
        None,
    )
    if chosen is None:
        return None
    evidence = [event_by_id[eid] for eid in chosen.evidence_event_ids if eid in event_by_id]
    ev_ids = {event.event_id for event in evidence}
    remaining = [event for event in history.events if event.event_id not in ev_ids]
    kept = {event.event_id for event in (evidence + remaining)[:history_events]}
    kept_events = tuple(event for event in history.events if event.event_id in kept)
    kept_ids = {event.event_id for event in kept_events}
    extras = [q for q in h_queries if q != chosen and set(q.evidence_event_ids) <= kept_ids]
    kept_queries = (chosen, *extras)[:queries]
    if not kept_queries:
        return None
    return replace(bundle, histories=(replace(history, events=kept_events),), queries=kept_queries)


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
        picked = _pick_smoke_bundle(bundle, history, history_events, queries, query_id)
        if picked is not None:
            return {source_id: picked}
    raise ValueError(
        f"no query with in-history evidence is available for smoke source: {source_id}"
    )


__all__ = [
    "DAILY_V1_SOURCE_VERSIONS",
    "CanonicalArtifacts",
    "CanonicalLauncherError",
    "CanonicalRunIdentity",
    "CanonicalSourcePaths",
    "DailySourceRegistryOptions",
    "build_daily_source_registry",
    "canonical_run_identity_from_payload",
    "history_artifact_path",
    "history_build_path",
    "history_from_mapping",
    "history_query_index_path",
    "load_selection_index",
    "materialize_daily_selection",
    "query_artifact_path",
    "query_from_mapping",
    "query_manifest_sha256",
    "query_result_path",
    "retrieval_snapshot_path",
    "selection_digest",
    "selection_index_path",
    "smoke_selection",
    "source_queries",
    "validate_frozen_selection",
]
