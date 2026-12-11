"""Snapshot loading, cutoff slicing, and single-query execution for QA cutoff replay."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.benchmark import QueryCase
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher.manifest import history_build_path, query_from_mapping
from mem_eval.engine.replay.cutoff_io import (
    QACutoffReplayError,
    QACutoffReplayOutcome,
    QACutoffReplayRequest,
    RankedReplaySource,
    ReplayCase,
    ReplayCaseExecution,
    ReplayRetrievalSnapshot,
    load_executions,
    load_histories,
    load_queries,
    read_replay_json,
    source_run_id,
    validate_source_run,
)
from mem_eval.metrics.evaluation_report import CANONICAL_CUTOFFS, QueryEvaluation
from mem_eval.model_access.llm_adapter import LLMAdapter
from mem_eval.model_access.task_protocol_runner import TaskProtocolRunner
from mem_eval.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER

_SHA256_LENGTH = 64
_MAX_SUPPORTED_CUTOFF = 200
_SnapshotRows = tuple[
    tuple[str, ...],
    tuple[str, ...],
    tuple[tuple[str, ...], ...],
    tuple[tuple[str, ...], ...],
]


@dataclass(frozen=True)
class _ResolvedCutoffSlice:
    ranked_unit_ids: tuple[str, ...]
    contents: tuple[str, ...]
    context_session_ids: tuple[tuple[str, ...], ...]
    events_by_item: tuple[tuple[str, ...], ...]
    provenance_status: str
    memory_retrieval_ms: float
    storage_recall_ms: float | None
    retrieval_hash: str
    used_snapshot: bool


def _validate_retrieval_binding(
    artifact_root: Path, retrieval: Mapping[str, Any], cutoff: int
) -> tuple[Path, str]:
    if retrieval.get("status") != "succeeded":
        raise QACutoffReplayError(f"query execution top{cutoff} retrieval did not succeed")
    if int(retrieval.get("requested_top_n", -1)) != cutoff:
        raise QACutoffReplayError(f"query execution top{cutoff} retrieval request binding differs")
    artifact_path = str(retrieval.get("artifact_path", "")).strip()
    expected_hash = str(retrieval.get("artifact_sha256", "")).strip()
    if not artifact_path or len(expected_hash) != _SHA256_LENGTH:
        raise QACutoffReplayError(f"query execution top{cutoff} lacks retrieval artifact binding")
    artifact = (artifact_root / artifact_path).resolve()
    if artifact_root not in artifact.parents or not artifact.is_file():
        raise QACutoffReplayError(f"query execution top{cutoff} retrieval artifact is missing")
    if sha256_file(artifact) != expected_hash:
        raise QACutoffReplayError(f"query execution top{cutoff} retrieval artifact hash differs")
    return artifact, expected_hash


def _validate_snapshot_payload(
    payload: Mapping[str, Any], execution: Mapping[str, Any], cutoff: int
) -> _SnapshotRows:
    identity_ok = (
        payload.get("schema_version") == 1
        and str(payload.get("query_id", "")) == str(execution.get("query_id", ""))
        and int(payload.get("requested_top_n", -1)) == cutoff
    )
    if not identity_ok or payload.get("status") != "succeeded":
        raise QACutoffReplayError(
            f"query execution top{cutoff} retrieval artifact identity differs"
        )
    ranked_unit_ids = tuple(str(value) for value in payload.get("ranked_unit_ids", ()))
    contents = tuple(str(value) for value in payload.get("contents", ()))
    if len(ranked_unit_ids) != len(contents):
        raise QACutoffReplayError(f"query execution top{cutoff} ranked ids and contents differ")
    session_rows = payload.get("context_session_ids")
    if not isinstance(session_rows, list) or len(session_rows) != len(contents):
        raise QACutoffReplayError(f"query execution top{cutoff} session rows do not align")
    event_rows = payload.get("events_by_item")
    if not isinstance(event_rows, list) or len(event_rows) != len(contents):
        raise QACutoffReplayError(f"query execution top{cutoff} event rows do not align")
    return (
        ranked_unit_ids,
        contents,
        tuple(tuple(str(val) for val in row) for row in session_rows),
        tuple(tuple(str(val) for val in row) for row in event_rows),
    )


def load_retrieval_snapshot(
    artifact_root: Path, execution: Mapping[str, Any], cutoff: int
) -> ReplayRetrievalSnapshot:
    """Load and verify one schema-v1 retrieval snapshot artifact for ``cutoff``."""
    cutoffs = execution.get("cutoffs")
    if not isinstance(cutoffs, Mapping):
        raise QACutoffReplayError("query execution cutoffs must be an object")
    row = cutoffs.get(str(cutoff))
    if not isinstance(row, Mapping):
        raise QACutoffReplayError(f"query execution has no retrieval for top{cutoff}")
    retrieval = row.get("retrieval")
    if not isinstance(retrieval, Mapping):
        raise QACutoffReplayError(f"query execution top{cutoff} retrieval did not succeed")
    artifact, expected_hash = _validate_retrieval_binding(artifact_root, retrieval, cutoff)
    payload = read_replay_json(artifact)
    ranked_unit_ids, contents, sessions, events = _validate_snapshot_payload(
        payload, execution, cutoff
    )
    storage_wall = payload.get("storage_recall_wall_ms")
    return ReplayRetrievalSnapshot(
        cutoff=cutoff,
        ranked_unit_ids=ranked_unit_ids,
        contents=contents,
        events_by_item=events,
        context_session_ids=sessions,
        provenance_status=str(payload.get("provenance_status", "supported")),
        source_retrieval_sha256=expected_hash,
        memory_retrieval_e2e_wall_ms=float(payload.get("public_wall_ms", 0.0)),
        storage_recall_wall_ms=None if storage_wall is None else float(storage_wall),
    )


def _normalize_cutoffs(cutoffs: Sequence[int]) -> tuple[int, ...]:
    normalized = tuple(sorted(dict.fromkeys(int(value) for value in cutoffs)))
    if not normalized or normalized[0] <= 0:
        raise QACutoffReplayError("cutoffs must contain positive integers")
    if normalized[-1] > _MAX_SUPPORTED_CUTOFF:
        raise QACutoffReplayError(
            f"this replay supports cutoffs no greater than {_MAX_SUPPORTED_CUTOFF}"
        )
    return normalized


def _build_replay_case(
    *,
    run_id: str,
    artifacts: Path,
    normalized_cutoffs: tuple[int, ...],
    query_entry: tuple[str, Mapping[str, Any]],
    exec_and_history: tuple[Path, Mapping[str, Any], Path, Mapping[str, Any]],
) -> ReplayCase:
    query_id, query_payload = query_entry
    exec_path, execution, hist_path, history = exec_and_history
    snapshots = {c: load_retrieval_snapshot(artifacts, execution, c) for c in normalized_cutoffs}
    largest = snapshots[normalized_cutoffs[-1]]
    query = query_from_mapping(query_payload["query"])
    if query.query_id != query_id:
        raise QACutoffReplayError(
            f"query artifact identity mismatch: {query.query_id} != {query_id}"
        )
    source_id = str(query_payload.get("source_id", "")).strip()
    context_profile_id = str(query_payload.get("context_profile_id", "")).strip()
    if not source_id or not context_profile_id:
        raise QACutoffReplayError(f"query artifact {query_id} lacks source/context profile")
    return ReplayCase(
        source_run_id=run_id,
        query=query,
        source_id=source_id,
        context_profile_id=context_profile_id,
        ranked_unit_ids=largest.ranked_unit_ids,
        contents=largest.contents,
        context_session_ids=largest.context_session_ids,
        key2ids={str(k): [str(v) for v in vs] for k, vs in history.get("key2ids", {}).items()},
        key_sessions={
            str(k): [str(v) for v in vs] for k, vs in history.get("key_sessions", {}).items()
        },
        source_query_execution_sha256=sha256_file(exec_path),
        source_history_build_sha256=sha256_file(hist_path),
        source_memory_retrieval_e2e_wall_ms=largest.memory_retrieval_e2e_wall_ms,
        source_storage_recall_wall_ms=largest.storage_recall_wall_ms or 0.0,
        retrieval_snapshots=snapshots,
    )


def load_qa_cutoff_cases(
    source_result: str | Path,
    *,
    cutoffs: Sequence[int],
    allow_failed_source: bool = False,
    artifact_root: str | Path | None = None,
) -> tuple[ReplayCase, ...]:
    """Load and validate all replayable schema-v4 cases from a canonical source run."""
    source = Path(source_result).expanduser().resolve()
    artifacts = (
        Path(artifact_root).expanduser().resolve() if artifact_root else source / "artifacts"
    )
    if not artifacts.is_dir():
        raise QACutoffReplayError(f"source artifact root does not exist: {artifacts}")
    normalized = _normalize_cutoffs(cutoffs)
    report = validate_source_run(source, allow_failed_source=allow_failed_source)
    query_count = int(report.get("query_count", 0))
    run_id = source_run_id(report, source)
    queries, histories, executions = (
        load_queries(artifacts),
        load_histories(artifacts),
        load_executions(source),
    )
    if query_count != len(queries) or query_count != len(executions):
        raise QACutoffReplayError(
            "source query count mismatch: "
            f"report={query_count} artifacts={len(queries)} executions={len(executions)}"
        )
    if set(queries) != set(executions):
        missing, extra = (
            sorted(set(queries) - set(executions)),
            sorted(set(executions) - set(queries)),
        )
        raise QACutoffReplayError(
            f"query artifact/execution mismatch: missing={missing[:5]} extra={extra[:5]}"
        )
    cases: list[ReplayCase] = []
    for query_id in sorted(queries):
        _, query_payload = queries[query_id]
        exec_path, execution = executions[query_id]
        history_id = str(query_payload.get("history_id", "")).strip()
        if not history_id or history_id not in histories:
            raise QACutoffReplayError(f"query {query_id} references unknown history {history_id!r}")
        hist_path, history = histories[history_id]
        if str(execution.get("history_id", "")).strip() != history_id:
            raise QACutoffReplayError(f"query execution {query_id} references a different history")
        cases.append(
            _build_replay_case(
                run_id=run_id,
                artifacts=artifacts,
                normalized_cutoffs=normalized,
                query_entry=(query_id, query_payload),
                exec_and_history=(exec_path, execution, hist_path, history),
            )
        )
    return tuple(cases)


def _load_v3_executions(source: Path, frozen: Mapping[str, Any]) -> dict[str, Path]:
    executions: dict[str, Path] = {}
    for path in sorted((source / "canonical-worker/query_eval").glob("*/query_execution.json")):
        execution = read_replay_json(path)
        query_id = execution["query_id"]
        if execution["schema_version"] != 3 or query_id not in frozen or query_id in executions:
            raise QACutoffReplayError(f"invalid ranked snapshot identity: {path}")
        executions[query_id] = path
    return executions


def _validate_v3_execution(
    path: Path, execution: Mapping[str, Any], history_id: str
) -> _SnapshotRows:
    items = execution["ranked_items"]
    ids = tuple(execution["ranked_unit_ids"])
    events = tuple(tuple(row) for row in execution["events_by_item"])
    sessions = tuple(tuple(row) for row in execution["context_session_ids"])
    aligned = len(ids) == len(events) == len(sessions)
    valid_items = tuple(item["unit_id"] for item in items) == ids and all(
        isinstance(item["content"], str) for item in items
    )
    if execution["history_id"] != history_id or not aligned or not valid_items:
        raise QACutoffReplayError(f"invalid ranked snapshot contents: {path}")
    return ids, tuple(item["content"] for item in items), events, sessions


def load_ranked_replay_source(
    source: Path, locomo_queries: Mapping[str, QueryCase]
) -> RankedReplaySource:
    """Load schema-v3 ranked snapshots for partial/full canonical QA replay."""
    artifacts = source / "artifacts"
    selection_path = artifacts / "canonical/selection.json"
    selection = read_replay_json(selection_path)
    frozen = selection["query_paths"]
    executions = _load_v3_executions(source, frozen)
    cases: list[ReplayCase] = []
    missing: dict[str, list[str]] = {}
    history_digests: dict[str, str] = {}
    evidence: dict[str, tuple[str, str, str]] = {}
    for query_id, relative_path in sorted(frozen.items()):
        query_path = artifacts / relative_path
        payload = read_replay_json(query_path)
        query, source_id = query_from_mapping(payload["query"]), payload["source_id"]
        if payload["schema_version"] != 2 or query.query_id != query_id:
            raise QACutoffReplayError(f"invalid frozen query identity: {query_path}")
        if source_id == "locomo_refined":
            current = locomo_queries.get(query_id)
            if current is None or replace(current, question_time=query.question_time) != query:
                raise QACutoffReplayError(f"LoCoMo query no longer matches: {query_id}")
            query = current
        path = executions.get(query_id)
        if path is None:
            missing.setdefault(source_id, []).append(query_id)
            continue
        execution = read_replay_json(path)
        ids, contents, events, sessions = _validate_v3_execution(path, execution, query.history_id)
        old = execution["cutoffs"][str(CANONICAL_CUTOFFS[-1])]["evaluation"]
        hist_digest = history_digests.setdefault(
            query.history_id, sha256_file(artifacts / history_build_path(query.history_id))
        )
        exec_digest = sha256_file(path)
        evidence[query_id] = (sha256_file(query_path), exec_digest, hist_digest)
        cases.append(
            ReplayCase(
                source_run_id=selection["run_id"],
                query=query,
                source_id=source_id,
                context_profile_id=payload["context_profile_id"],
                ranked_unit_ids=ids,
                contents=contents,
                context_session_ids=sessions,
                key2ids={},
                key_sessions={},
                source_query_execution_sha256=exec_digest,
                source_history_build_sha256=hist_digest,
                source_memory_retrieval_e2e_wall_ms=old["metrics"]["memory_retrieval_e2e_wall_ms"],
                source_storage_recall_wall_ms=old["metrics"]["storage_recall_wall_ms"],
                events_by_item=events,
                feature_arm=old["feature_arm"],
            )
        )
    if not cases:
        raise QACutoffReplayError("no eligible ranked snapshots")
    return RankedReplaySource(
        tuple(cases),
        {key: tuple(values) for key, values in missing.items()},
        canonical_sha256([sha256_file(selection_path), evidence, missing]),
    )


def inverse_units(key2ids: Mapping[str, list[str]]) -> dict[str, list[str]]:
    """Invert ``event_id -> [unit_id, ...]`` into sorted ``unit_id -> [event_id, ...]``."""
    inverse: dict[str, list[str]] = {}
    for event_id, unit_ids in key2ids.items():
        for unit_id in unit_ids:
            inverse.setdefault(unit_id, []).append(event_id)
    for values in inverse.values():
        values.sort()
    return inverse


def ranked_event_sessions(
    ranked_unit_ids: Sequence[str],
    inverse: Mapping[str, list[str]],
    key_sessions: Mapping[str, list[str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Expand ranked unit IDs into unique ordered event IDs and their session tuples."""
    events: list[str] = []
    sessions: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for unit_id in ranked_unit_ids:
        for event_id in inverse.get(unit_id, ()):
            if event_id not in seen:
                seen.add(event_id)
                events.append(event_id)
                sessions.append(tuple(sorted(set(key_sessions.get(event_id, ())))) or (event_id,))
    return tuple(events), tuple(sessions)


def snapshot_event_sessions(
    events_by_item: Sequence[Sequence[str]], sessions_by_item: Sequence[Sequence[str]]
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Expand per-item event rows into unique ordered event IDs and session tuples."""
    if len(events_by_item) != len(sessions_by_item):
        raise QACutoffReplayError("retrieval event rows and session rows differ")
    events: list[str] = []
    sessions: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for event_ids, session_ids in zip(events_by_item, sessions_by_item, strict=True):
        for event_id in event_ids:
            if event_id not in seen:
                seen.add(event_id)
                events.append(event_id)
                sessions.append(tuple(session_ids) or (event_id,))
    return tuple(events), tuple(sessions)


def case_retrieval_hash(case: ReplayCase, cutoff: int) -> str:
    """Return the retrieval snapshot digest for ``cutoff``, or the execution digest."""
    snap = case.retrieval_snapshots.get(cutoff)
    return snap.source_retrieval_sha256 if snap is not None else case.source_query_execution_sha256


def _slice_case_for_cutoff(case: ReplayCase, cutoff: int) -> _ResolvedCutoffSlice:
    snap = case.retrieval_snapshots.get(cutoff)
    if snap is not None:
        return _ResolvedCutoffSlice(
            snap.ranked_unit_ids[:cutoff],
            snap.contents[:cutoff],
            snap.context_session_ids[:cutoff],
            snap.events_by_item[:cutoff],
            snap.provenance_status,
            snap.memory_retrieval_e2e_wall_ms,
            snap.storage_recall_wall_ms,
            snap.source_retrieval_sha256,
            True,
        )
    ranked = case.ranked_unit_ids[:cutoff]
    if case.events_by_item is None:
        inverted = inverse_units(case.key2ids)
        events_by_item = tuple(tuple(inverted.get(uid, ())) for uid in ranked)
    else:
        events_by_item = case.events_by_item[:cutoff]
    return _ResolvedCutoffSlice(
        ranked,
        case.contents[:cutoff],
        case.context_session_ids[:cutoff],
        events_by_item,
        "supported",
        case.source_memory_retrieval_e2e_wall_ms,
        case.source_storage_recall_wall_ms,
        case.source_query_execution_sha256,
        False,
    )


def execute_replay_case(
    case: ReplayCase, cutoff: int, answer_adapter: LLMAdapter, judge_adapter: LLMAdapter
) -> ReplayCaseExecution:
    """Run Answer and Judge protocols for one ``ReplayCase`` at ``cutoff``."""
    sliced = _slice_case_for_cutoff(case, cutoff)
    query = replace(
        case.query,
        metadata={
            **case.query.metadata,
            "source_id": case.source_id,
            "query_id": case.query.query_id,
            "question_type": case.query.raw_family,
            "replay_cutoff": str(cutoff),
        },
    )
    protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(query, source_id=case.source_id)
    execution = TaskProtocolRunner(
        protocol=protocol,
        binding=binding,
        answer_adapter=answer_adapter,
        judge_adapter=judge_adapter,
    ).execute(
        query,
        sliced.contents,
        context_session_ids=sliced.context_session_ids,
        observe_answer_input=lambda _answer_input: None,
    )
    if not sliced.used_snapshot and case.events_by_item is not None:
        ranked_event_ids: tuple[str, ...] = tuple(
            {event: None for row in sliced.events_by_item for event in row}
        )
        returned_session_ids: tuple[tuple[str, ...], ...] = ()
    else:
        ranked_event_ids, returned_session_ids = snapshot_event_sessions(
            sliced.events_by_item, sliced.context_session_ids
        )
    has_hit = execution.cache_status == "hit" or bool(getattr(execution, "has_cache_hit", False))
    total_latency = execution.answer_latency_ms + execution.judge_latency_ms
    evaluation = QueryEvaluation(
        query_id=query.query_id,
        source_id=case.source_id,
        history_id=query.history_id,
        canonical_family=query.canonical_family,
        raw_family=query.raw_family,
        protocol_id=execution.protocol_id,
        context_profile_id=case.context_profile_id,
        feature_arm=case.feature_arm,
        top_k=cutoff,
        status="succeeded",
        provenance_status=sliced.provenance_status,
        usage_observed=True,
        ranked_event_ids=ranked_event_ids,
        relevant_event_ids=query.evidence_event_ids,
        returned_session_ids=returned_session_ids,
        events_by_item=sliced.events_by_item,
        sessions_by_item=sliced.context_session_ids,
        gold_session_ids=query.answer_session_ids,
        judge_score=execution.judge.score,
        judge_passed=execution.judge.passed,
        primary_metric_name=execution.judge.primary_metric_name,
        primary_metric_value=execution.judge.primary_metric_value,
        cache_status=execution.cache_status,
        prompt_tokens=execution.prompt_tokens,
        completion_tokens=execution.completion_tokens,
        upstream_requests=execution.upstream_requests,
        latency_ms=total_latency,
        upstream_latency_ms=None if has_hit else total_latency,
        metrics={
            "answer_latency_ms": execution.answer_latency_ms,
            "judge_latency_ms": execution.judge_latency_ms,
            "retrieved_context_count": float(len(sliced.contents)),
            "judge_output_count": float(len(execution.judge_outputs)),
            "source_memory_retrieval_e2e_wall_ms": sliced.memory_retrieval_ms,
            "source_storage_recall_wall_ms": sliced.storage_recall_ms or 0.0,
        },
    )
    return ReplayCaseExecution(evaluation, execution, sliced.retrieval_hash)


__all__ = [
    "QACutoffReplayError",
    "QACutoffReplayOutcome",
    "QACutoffReplayRequest",
    "RankedReplaySource",
    "ReplayCase",
    "ReplayCaseExecution",
    "ReplayRetrievalSnapshot",
    "case_retrieval_hash",
    "execute_replay_case",
    "inverse_units",
    "load_qa_cutoff_cases",
    "load_ranked_replay_source",
    "load_retrieval_snapshot",
    "ranked_event_sessions",
    "snapshot_event_sessions",
]
