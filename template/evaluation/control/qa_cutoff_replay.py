"""Replay Answer/Judge against stored retrieval cutoffs from a completed run."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean, median, quantiles
from typing import Any, Mapping, Sequence

from ..contracts.benchmark import QueryCase, TaskFamily
from ..contracts.specs import canonical_sha256
from ..metrics.evaluation_report import (
    CANONICAL_CUTOFFS,
    QueryEvaluation,
    build_evaluation_report,
    summarize_primary_scores,
    write_evaluation_report,
)
from ..model_access.llm_adapter import LLMAdapter
from ..model_access.task_protocol_runner import ProtocolExecution, TaskProtocolRunner
from ..model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from ..sut.observer import snapshot_value
from .canonical_launcher import history_build_path, query_from_mapping, query_result_path


class QACutoffReplayError(RuntimeError):
    """A source run cannot be replayed without changing its semantics."""


@dataclass(frozen=True)
class ReplayRetrievalSnapshot:
    cutoff: int
    ranked_unit_ids: tuple[str, ...]
    contents: tuple[str, ...]
    events_by_item: tuple[tuple[str, ...], ...]
    context_session_ids: tuple[tuple[str, ...], ...]
    provenance_status: str
    source_retrieval_sha256: str
    memory_retrieval_e2e_wall_ms: float
    storage_recall_wall_ms: float | None


@dataclass(frozen=True)
class ReplayCase:
    source_run_id: str
    query: QueryCase
    source_id: str
    context_profile_id: str
    ranked_unit_ids: tuple[str, ...]
    contents: tuple[str, ...]
    context_session_ids: tuple[tuple[str, ...], ...]
    key2ids: Mapping[str, list[str]]
    key_sessions: Mapping[str, list[str]]
    source_query_execution_sha256: str
    source_history_build_sha256: str
    source_memory_retrieval_e2e_wall_ms: float
    source_storage_recall_wall_ms: float
    retrieval_snapshots: Mapping[int, ReplayRetrievalSnapshot] = field(
        default_factory=dict
    )
    events_by_item: tuple[tuple[str, ...], ...] | None = None
    feature_arm: str = "baseline"


@dataclass(frozen=True)
class RankedReplaySource:
    cases: tuple[ReplayCase, ...]
    missing: Mapping[str, tuple[str, ...]]
    evidence_sha256: str


@dataclass(frozen=True)
class ReplayCaseExecution:
    evaluation: QueryEvaluation
    execution: ProtocolExecution
    source_retrieval_sha256: str


@dataclass(frozen=True)
class QACutoffReplayOutcome:
    evaluations: Mapping[int, tuple[QueryEvaluation, ...]]
    completed: Mapping[int, int]
    skipped: Mapping[int, int]
    failed: Mapping[int, int]
    reports: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not any(self.failed.values())


def _read_json(path: Path) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QACutoffReplayError(f"cannot read JSON artifact: {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise QACutoffReplayError(f"expected JSON object: {path}")
    return payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(snapshot_value(payload), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _validate_source(
    source_result: Path,
    *,
    allow_failed_source: bool = False,
) -> Mapping[str, Any]:
    complete = (source_result / "EXPERIMENT_COMPLETE").is_file()
    failed = (source_result / "EXPERIMENT_FAILED").is_file()
    if complete and failed:
        raise QACutoffReplayError("source run has conflicting terminal markers")
    if not complete and not (allow_failed_source and failed):
        raise QACutoffReplayError(
            f"source run is not complete: {source_result / 'EXPERIMENT_COMPLETE'}"
        )
    report = _read_json(source_result / "report.json")
    if report.get("report_kind") != "canonical_memory_evaluation":
        raise QACutoffReplayError("source report kind is not canonical_memory_evaluation")
    query_count = report.get("query_count")
    status_counts = report.get("status_counts")
    if (
        type(query_count) is not int
        or query_count <= 0
        or not isinstance(status_counts, Mapping)
        or sum(
            value
            for value in status_counts.values()
            if type(value) is int
        )
        != query_count
    ):
        raise QACutoffReplayError(
            f"source report has invalid status counts: {status_counts!r}"
        )
    if complete and status_counts != {"succeeded": query_count}:
        raise QACutoffReplayError(
            f"source report is not fully successful: {status_counts!r}"
        )
    if failed and status_counts.get("failed", 0) <= 0:
        raise QACutoffReplayError("failed source report has no failed query")
    return report


def _load_histories(
    artifact_root: Path,
) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    result: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((artifact_root / "canonical/history-builds").glob("*.json")):
        payload = _read_json(path)
        history_id = str(payload.get("history_id", "")).strip()
        if payload.get("schema_version") not in {2, 3}:
            raise QACutoffReplayError(
                f"history artifact schema is not v2/v3: {path}"
            )
        if not history_id or history_id in result:
            raise QACutoffReplayError(
                f"history artifact id is missing or duplicated: {history_id!r}"
            )
        result[history_id] = (path, payload)
    return result


def _load_queries(
    artifact_root: Path,
) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    result: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted((artifact_root / "canonical/queries").glob("*.json")):
        payload = _read_json(path)
        raw_query = payload.get("query")
        if payload.get("schema_version") != 2:
            raise QACutoffReplayError(f"query artifact schema is not v2: {path}")
        if not isinstance(raw_query, Mapping):
            raise QACutoffReplayError(f"query artifact has no query object: {path}")
        query_id = str(raw_query.get("query_id", "")).strip()
        if not query_id or query_id in result:
            raise QACutoffReplayError(
                f"query artifact id is missing or duplicated: {query_id!r}"
            )
        result[query_id] = (path, payload)
    return result


def _load_executions(source: Path) -> dict[str, tuple[Path, Mapping[str, Any]]]:
    result: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for path in sorted(
        (source / "canonical-worker/query_eval").glob("*/query_execution.json")
    ):
        payload = _read_json(path)
        query_id = str(payload.get("query_id", "")).strip()
        if payload.get("schema_version") != 4:
            raise QACutoffReplayError(
                f"query execution schema is not v4: {path}"
            )
        if not query_id or query_id in result:
            raise QACutoffReplayError(
                f"query execution id is missing or duplicated: {query_id!r}"
            )
        result[query_id] = (path, payload)
    return result


def _source_run_id(report: Mapping[str, Any], source: Path) -> str:
    campaign = report.get("campaign")
    if isinstance(campaign, Mapping):
        value = str(campaign.get("run_id", "")).strip()
        if value:
            return value
    return source.name


def _load_retrieval_snapshot(
    artifact_root: Path,
    execution: Mapping[str, Any],
    cutoff: int,
) -> ReplayRetrievalSnapshot:
    cutoffs = execution.get("cutoffs")
    if not isinstance(cutoffs, Mapping):
        raise QACutoffReplayError("query execution cutoffs must be an object")
    row = cutoffs.get(str(cutoff))
    if not isinstance(row, Mapping):
        raise QACutoffReplayError(
            f"query execution has no retrieval for top{cutoff}"
        )
    retrieval = row.get("retrieval")
    if not isinstance(retrieval, Mapping) or retrieval.get("status") != "succeeded":
        raise QACutoffReplayError(
            f"query execution top{cutoff} retrieval did not succeed"
        )
    if int(retrieval.get("requested_top_n", -1)) != cutoff:
        raise QACutoffReplayError(
            f"query execution top{cutoff} retrieval request binding differs"
        )
    artifact_path = str(retrieval.get("artifact_path", "")).strip()
    expected_hash = str(retrieval.get("artifact_sha256", "")).strip()
    if not artifact_path or len(expected_hash) != 64:
        raise QACutoffReplayError(
            f"query execution top{cutoff} lacks retrieval artifact binding"
        )
    artifact = (artifact_root / artifact_path).resolve()
    if artifact_root not in artifact.parents or not artifact.is_file():
        raise QACutoffReplayError(
            f"query execution top{cutoff} retrieval artifact is missing"
        )
    if _sha256_file(artifact) != expected_hash:
        raise QACutoffReplayError(
            f"query execution top{cutoff} retrieval artifact hash differs"
        )
    payload = _read_json(artifact)
    if (
        payload.get("schema_version") != 1
        or str(payload.get("query_id", "")) != str(execution.get("query_id", ""))
        or int(payload.get("requested_top_n", -1)) != cutoff
        or payload.get("status") != "succeeded"
    ):
        raise QACutoffReplayError(
            f"query execution top{cutoff} retrieval artifact identity differs"
        )
    ranked_unit_ids = tuple(
        str(value) for value in payload.get("ranked_unit_ids", ())
    )
    contents = tuple(str(value) for value in payload.get("contents", ()))
    session_rows = payload.get("context_session_ids")
    if len(ranked_unit_ids) != len(contents):
        raise QACutoffReplayError(
            f"query execution top{cutoff} ranked ids and contents differ"
        )
    if not isinstance(session_rows, list) or len(session_rows) != len(contents):
        raise QACutoffReplayError(
            f"query execution top{cutoff} session rows do not align"
        )
    context_session_ids = tuple(
        tuple(str(value) for value in row) for row in session_rows
    )
    event_rows = payload.get("events_by_item")
    if not isinstance(event_rows, list) or len(event_rows) != len(contents):
        raise QACutoffReplayError(
            f"query execution top{cutoff} event rows do not align"
        )
    events_by_item = tuple(
        tuple(str(value) for value in row) for row in event_rows
    )
    storage_wall = payload.get("storage_recall_wall_ms")
    return ReplayRetrievalSnapshot(
        cutoff=cutoff,
        ranked_unit_ids=ranked_unit_ids,
        contents=contents,
        events_by_item=events_by_item,
        context_session_ids=context_session_ids,
        provenance_status=str(
            payload.get("provenance_status", "supported")
        ),
        source_retrieval_sha256=expected_hash,
        memory_retrieval_e2e_wall_ms=float(
            payload.get("public_wall_ms", 0.0)
        ),
        storage_recall_wall_ms=(
            None if storage_wall is None else float(storage_wall)
        ),
    )


def load_qa_cutoff_cases(
    source_result: str | Path,
    *,
    cutoffs: Sequence[int],
    allow_failed_source: bool = False,
    artifact_root: str | Path | None = None,
) -> tuple[ReplayCase, ...]:
    source = Path(source_result).expanduser().resolve()
    artifacts = (
        Path(artifact_root).expanduser().resolve()
        if artifact_root is not None
        else source / "artifacts"
    )
    if not artifacts.is_dir():
        raise QACutoffReplayError(f"source artifact root does not exist: {artifacts}")
    normalized = tuple(sorted(dict.fromkeys(int(value) for value in cutoffs)))
    if not normalized or normalized[0] <= 0:
        raise QACutoffReplayError("cutoffs must contain positive integers")
    if normalized[-1] > 200:
        raise QACutoffReplayError("this replay supports cutoffs no greater than 200")
    report = _validate_source(
        source,
        allow_failed_source=allow_failed_source,
    )
    query_count = int(report.get("query_count", 0))
    source_run_id = _source_run_id(report, source)
    queries = _load_queries(artifacts)
    histories = _load_histories(artifacts)
    executions = _load_executions(source)
    if query_count != len(queries) or query_count != len(executions):
        raise QACutoffReplayError(
            "source query count mismatch: "
            f"report={query_count} artifacts={len(queries)} executions={len(executions)}"
        )
    if set(queries) != set(executions):
        missing = sorted(set(queries) - set(executions))
        extra = sorted(set(executions) - set(queries))
        raise QACutoffReplayError(
            f"query artifact/execution mismatch: missing={missing[:5]} extra={extra[:5]}"
        )

    result: list[ReplayCase] = []
    for query_id in sorted(queries):
        _, query_payload = queries[query_id]
        execution_path, execution = executions[query_id]
        history_id = str(query_payload.get("history_id", "")).strip()
        if not history_id or history_id not in histories:
            raise QACutoffReplayError(
                f"query {query_id} references unknown history {history_id!r}"
            )
        history_path, history = histories[history_id]
        if str(execution.get("history_id", "")).strip() != history_id:
            raise QACutoffReplayError(
                f"query execution {query_id} references a different history"
            )
        snapshots = {
            cutoff: _load_retrieval_snapshot(artifacts, execution, cutoff)
            for cutoff in normalized
        }
        largest = snapshots[normalized[-1]]
        query = query_from_mapping(query_payload["query"])
        if query.query_id != query_id:
            raise QACutoffReplayError(
                f"query artifact identity mismatch: {query.query_id} != {query_id}"
            )
        source_id = str(query_payload.get("source_id", "")).strip()
        context_profile_id = str(
            query_payload.get("context_profile_id", "")
        ).strip()
        if not source_id or not context_profile_id:
            raise QACutoffReplayError(
                f"query artifact {query_id} lacks source/context profile"
            )
        result.append(
            ReplayCase(
                source_run_id=source_run_id,
                query=query,
                source_id=source_id,
                context_profile_id=context_profile_id,
                ranked_unit_ids=largest.ranked_unit_ids,
                contents=largest.contents,
                context_session_ids=largest.context_session_ids,
                key2ids={
                    str(key): [str(value) for value in values]
                    for key, values in history.get("key2ids", {}).items()
                },
                key_sessions={
                    str(key): [str(value) for value in values]
                    for key, values in history.get("key_sessions", {}).items()
                },
                source_query_execution_sha256=_sha256_file(execution_path),
                source_history_build_sha256=_sha256_file(history_path),
                source_memory_retrieval_e2e_wall_ms=(
                    largest.memory_retrieval_e2e_wall_ms
                ),
                source_storage_recall_wall_ms=(
                    largest.storage_recall_wall_ms or 0.0
                ),
                retrieval_snapshots=snapshots,
            )
        )
    return tuple(result)


def load_ranked_replay_source(
    source: Path,
    locomo_queries: Mapping[str, QueryCase],
) -> RankedReplaySource:
    artifacts = source / "artifacts"
    selection_path = artifacts / "canonical/selection.json"
    selection = _read_json(selection_path)
    frozen = selection["query_paths"]
    executions = {}
    for path in sorted((source / "canonical-worker/query_eval").glob("*/query_execution.json")):
        execution = _read_json(path)
        query_id = execution["query_id"]
        if execution["schema_version"] != 3 or query_id not in frozen or query_id in executions:
            raise QACutoffReplayError(f"invalid ranked snapshot identity: {path}")
        executions[query_id] = path
    cases = []
    missing: dict[str, list[str]] = {}
    history_digests: dict[str, str] = {}
    evidence = {}
    for query_id, relative_path in sorted(frozen.items()):
        query_path = artifacts / relative_path
        payload = _read_json(query_path)
        query = query_from_mapping(payload["query"])
        source_id = payload["source_id"]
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
        execution = _read_json(path)
        items = execution["ranked_items"]
        ids = tuple(execution["ranked_unit_ids"])
        events = tuple(tuple(row) for row in execution["events_by_item"])
        sessions = tuple(tuple(row) for row in execution["context_session_ids"])
        if (
            execution["history_id"] != query.history_id
            or tuple(item["unit_id"] for item in items) != ids
            or not len(ids) == len(events) == len(sessions)
            or not all(isinstance(item["content"], str) for item in items)
        ):
            raise QACutoffReplayError(f"invalid ranked snapshot contents: {path}")
        old = execution["cutoffs"][str(CANONICAL_CUTOFFS[-1])]["evaluation"]
        if query.history_id not in history_digests:
            history_digests[query.history_id] = _sha256_file(
                artifacts / history_build_path(query.history_id)
            )
        execution_digest = _sha256_file(path)
        evidence[query_id] = (
            _sha256_file(query_path), execution_digest, history_digests[query.history_id]
        )
        cases.append(ReplayCase(
            source_run_id=selection["run_id"],
            query=query,
            source_id=source_id,
            context_profile_id=payload["context_profile_id"],
            ranked_unit_ids=ids,
            contents=tuple(item["content"] for item in items),
            context_session_ids=sessions,
            key2ids={},
            key_sessions={},
            source_query_execution_sha256=execution_digest,
            source_history_build_sha256=history_digests[query.history_id],
            source_memory_retrieval_e2e_wall_ms=old["metrics"]["memory_retrieval_e2e_wall_ms"],
            source_storage_recall_wall_ms=old["metrics"]["storage_recall_wall_ms"],
            events_by_item=events,
            feature_arm=old["feature_arm"],
        ))
    if not cases:
        raise QACutoffReplayError("no eligible ranked snapshots")
    return RankedReplaySource(
        tuple(cases),
        {key: tuple(values) for key, values in missing.items()},
        canonical_sha256([_sha256_file(selection_path), evidence, missing]),
    )


def _inverse_units(key2ids: Mapping[str, list[str]]) -> dict[str, list[str]]:
    inverse: dict[str, list[str]] = {}
    for event_id, unit_ids in key2ids.items():
        for unit_id in unit_ids:
            inverse.setdefault(unit_id, []).append(event_id)
    for values in inverse.values():
        values.sort()
    return inverse


def _ranked_event_sessions(
    ranked_unit_ids: Sequence[str],
    inverse: Mapping[str, list[str]],
    key_sessions: Mapping[str, list[str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    events: list[str] = []
    sessions: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for unit_id in ranked_unit_ids:
        for event_id in inverse.get(unit_id, ()):
            if event_id in seen:
                continue
            seen.add(event_id)
            events.append(event_id)
            sessions.append(
                tuple(sorted(set(key_sessions.get(event_id, ())))) or (event_id,)
            )
    return tuple(events), tuple(sessions)


def _snapshot_event_sessions(
    events_by_item: Sequence[Sequence[str]],
    sessions_by_item: Sequence[Sequence[str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    if len(events_by_item) != len(sessions_by_item):
        raise QACutoffReplayError(
            "retrieval event rows and session rows differ"
        )
    events: list[str] = []
    sessions: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for event_ids, session_ids in zip(events_by_item, sessions_by_item):
        for event_id in event_ids:
            if event_id in seen:
                continue
            seen.add(event_id)
            events.append(event_id)
            sessions.append(tuple(session_ids) or (event_id,))
    return tuple(events), tuple(sessions)


def _result_path(output_root: Path, cutoff: int, query_id: str) -> Path:
    return (
        output_root
        / f"top{cutoff}"
        / "artifacts"
        / "canonical"
        / "query-results"
        / Path(query_result_path(query_id)).name
    )


def _completed_result(
    path: Path,
    cutoff: int,
    query_id: str,
    qa_prompt_profile_id: str,
    source_retrieval_sha256: str,
) -> Mapping[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = _read_json(path)
    except QACutoffReplayError:
        return None
    evaluation = payload.get("evaluation")
    if payload.get("schema_version") != 2:
        return None
    if not isinstance(evaluation, Mapping):
        return None
    if (
        str(evaluation.get("query_id", "")) != query_id
        or int(evaluation.get("top_k", 0)) != cutoff
        or str(evaluation.get("status", "")) != "succeeded"
    ):
        return None
    binding = payload.get("protocol_binding")
    if (
        not isinstance(binding, Mapping)
        or str(binding.get("qa_prompt_profile_id", ""))
        != qa_prompt_profile_id
    ):
        return None
    replay = payload.get("replay")
    if (
        not isinstance(replay, Mapping)
        or str(replay.get("source_retrieval_sha256", ""))
        != source_retrieval_sha256
    ):
        return None
    return payload


def _case_retrieval_hash(case: ReplayCase, cutoff: int) -> str:
    snapshot = case.retrieval_snapshots.get(cutoff)
    return (
        snapshot.source_retrieval_sha256
        if snapshot is not None
        else case.source_query_execution_sha256
    )


def _execute_case(
    case: ReplayCase,
    cutoff: int,
    answer_adapter: LLMAdapter,
    judge_adapter: LLMAdapter,
) -> ReplayCaseExecution:
    snapshot = case.retrieval_snapshots.get(cutoff)
    if snapshot is None:
        ranked_unit_ids = case.ranked_unit_ids[:cutoff]
        contents = case.contents[:cutoff]
        context_session_ids = case.context_session_ids[:cutoff]
        if case.events_by_item is None:
            events_by_item = tuple(
                tuple(_inverse_units(case.key2ids).get(unit_id, ()))
                for unit_id in ranked_unit_ids
            )
        else:
            events_by_item = case.events_by_item[:cutoff]
        memory_retrieval_ms = case.source_memory_retrieval_e2e_wall_ms
        storage_recall_ms = case.source_storage_recall_wall_ms
        retrieval_hash = case.source_query_execution_sha256
    else:
        ranked_unit_ids = snapshot.ranked_unit_ids[:cutoff]
        contents = snapshot.contents[:cutoff]
        context_session_ids = snapshot.context_session_ids[:cutoff]
        events_by_item = snapshot.events_by_item[:cutoff]
        provenance_status = snapshot.provenance_status
        memory_retrieval_ms = snapshot.memory_retrieval_e2e_wall_ms
        storage_recall_ms = snapshot.storage_recall_wall_ms
        retrieval_hash = snapshot.source_retrieval_sha256
    if snapshot is None:
        provenance_status = "supported"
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
    protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
        query,
        source_id=case.source_id,
    )
    execution = TaskProtocolRunner(
        protocol=protocol,
        binding=binding,
        answer_adapter=answer_adapter,
        judge_adapter=judge_adapter,
    ).execute(
        query,
        contents,
        context_session_ids=context_session_ids,
        observe_answer_input=lambda _answer_input: None,
    )
    sessions_by_item = context_session_ids
    if snapshot is None and case.events_by_item is not None:
        ranked_event_ids = tuple(
            dict.fromkeys(event for row in events_by_item for event in row)
        )
        returned_session_ids = ()
    else:
        ranked_event_ids, returned_session_ids = _snapshot_event_sessions(
            events_by_item,
            context_session_ids,
        )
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
        provenance_status=provenance_status,
        usage_observed=True,
        ranked_event_ids=ranked_event_ids,
        relevant_event_ids=query.evidence_event_ids,
        returned_session_ids=returned_session_ids,
        events_by_item=events_by_item,
        sessions_by_item=sessions_by_item,
        gold_session_ids=query.answer_session_ids,
        judge_score=execution.judge.score,
        judge_passed=execution.judge.passed,
        primary_metric_name=execution.judge.primary_metric_name,
        primary_metric_value=execution.judge.primary_metric_value,
        cache_status=execution.cache_status,
        prompt_tokens=execution.prompt_tokens,
        completion_tokens=execution.completion_tokens,
        upstream_requests=execution.upstream_requests,
        latency_ms=execution.answer_latency_ms + execution.judge_latency_ms,
        upstream_latency_ms=(
            execution.answer_latency_ms + execution.judge_latency_ms
            if (
                execution.cache_status != "hit"
                and not getattr(execution, "has_cache_hit", False)
            )
            else None
        ),
        metrics={
            "answer_latency_ms": execution.answer_latency_ms,
            "judge_latency_ms": execution.judge_latency_ms,
            "retrieved_context_count": float(len(case.contents[:cutoff])),
            "judge_output_count": float(len(execution.judge_outputs)),
            "source_memory_retrieval_e2e_wall_ms": (
                memory_retrieval_ms
            ),
            "source_storage_recall_wall_ms": (
                storage_recall_ms or 0.0
            ),
        },
    )
    return ReplayCaseExecution(
        evaluation=evaluation,
        execution=execution,
        source_retrieval_sha256=retrieval_hash,
    )


def _evaluation_from_result(payload: Mapping[str, Any]) -> QueryEvaluation:
    raw = payload["evaluation"]
    return QueryEvaluation(
        query_id=str(raw["query_id"]),
        source_id=str(raw["source_id"]),
        history_id=str(raw["history_id"]),
        canonical_family=TaskFamily(str(raw["canonical_family"])),
        raw_family=str(raw["raw_family"]),
        protocol_id=str(raw["protocol_id"]),
        context_profile_id=str(raw["context_profile_id"]),
        feature_arm=str(raw["feature_arm"]),
        top_k=int(raw["top_k"]),
        status=str(raw["status"]),
        retrieval_status=raw.get("retrieval_status"),
        qa_status=raw.get("qa_status"),
        provenance_status=str(
            raw.get("provenance_status", "supported")
        ),
        usage_observed=bool(raw.get("usage_observed", False)),
        ranked_event_ids=tuple(
            str(item) for item in raw.get("ranked_event_ids", ())
        ),
        relevant_event_ids=tuple(
            str(item) for item in raw.get("relevant_event_ids", ())
        ),
        returned_session_ids=tuple(
            tuple(str(value) for value in row)
            for row in raw.get("returned_session_ids", ())
        ),
        events_by_item=(
            tuple(map(tuple, raw["events_by_item"]))
            if raw.get("events_by_item") is not None
            else None
        ),
        sessions_by_item=(
            tuple(map(tuple, raw["sessions_by_item"]))
            if raw.get("sessions_by_item") is not None
            else None
        ),
        gold_session_ids=tuple(
            str(item) for item in raw.get("gold_session_ids", ())
        ),
        answer_score=raw.get("answer_score"),
        judge_score=raw.get("judge_score"),
        judge_passed=raw.get("judge_passed"),
        primary_metric_name=str(raw.get("primary_metric_name", "")),
        primary_metric_value=raw.get("primary_metric_value"),
        cache_status=str(raw.get("cache_status", "unknown")),
        prompt_tokens=int(raw.get("prompt_tokens", 0)),
        completion_tokens=int(raw.get("completion_tokens", 0)),
        upstream_requests=int(raw.get("upstream_requests", 0)),
        latency_ms=raw.get("latency_ms"),
        upstream_latency_ms=raw.get("upstream_latency_ms"),
        metrics={
            str(key): float(value)
            for key, value in raw.get("metrics", {}).items()
        },
    )


def _distribution(values: Sequence[float]) -> Mapping[str, float | int | None]:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return {
            "count": 0,
            "avg": None,
            "p50": None,
            "p95": None,
            "p99": None,
            "min": None,
            "max": None,
        }
    return {
        "count": len(ordered),
        "avg": fmean(ordered),
        "p50": median(ordered),
        "p95": (
            quantiles(ordered, n=100, method="inclusive")[94]
            if len(ordered) >= 2
            else ordered[0]
        ),
        "p99": (
            quantiles(ordered, n=100, method="inclusive")[98]
            if len(ordered) >= 2
            else ordered[0]
        ),
        "min": ordered[0],
        "max": ordered[-1],
    }


def _summary(cutoff: int, evaluations: Sequence[QueryEvaluation]) -> Mapping[str, Any]:
    successful = [item for item in evaluations if item.status == "succeeded"]
    cost_items = [item for item in evaluations if item.usage_observed]
    judge = [
        1.0 if item.judge_passed else 0.0
        for item in successful
        if item.judge_passed is not None
    ]
    cache = Counter(item.cache_status for item in successful)
    return {
        "top_k": cutoff,
        "query_count": len(evaluations),
        "status_counts": dict(
            sorted(Counter(item.status for item in evaluations).items())
        ),
        "judge_count": len(judge),
        "judge_pass_count": int(sum(judge)),
        "judge_output_count": sum(
            int(item.metrics.get("judge_output_count", 0.0))
            for item in successful
        ),
        "primary_scores": summarize_primary_scores(successful),
        "cache_counts": dict(sorted(cache.items())),
        "observed_cost_query_count": len(cost_items),
        "missing_cost_query_count": len(evaluations) - len(cost_items),
        "prompt_tokens": sum(item.prompt_tokens for item in cost_items),
        "completion_tokens": sum(
            item.completion_tokens for item in cost_items
        ),
        "total_tokens": sum(
            item.prompt_tokens + item.completion_tokens for item in cost_items
        ),
        "upstream_requests": sum(
            item.upstream_requests for item in cost_items
        ),
        "answer_judge_latency_ms": _distribution(
            [
                float(item.latency_ms)
                for item in successful
                if item.latency_ms is not None
            ]
        ),
    }


def run_qa_cutoff_replay(
    cases: Sequence[ReplayCase],
    cutoffs: Sequence[int],
    output_root: str | Path,
    answer_adapter: LLMAdapter,
    judge_adapter: LLMAdapter,
    workers: int,
    task_attempts: int = 3,
    query_ids: Sequence[str] = (),
    *,
    allow_partial_report: bool = False,
) -> QACutoffReplayOutcome:
    if workers <= 0:
        raise QACutoffReplayError("workers must be positive")
    if task_attempts <= 0:
        raise QACutoffReplayError("task_attempts must be positive")
    normalized_cutoffs = tuple(
        sorted(dict.fromkeys(int(value) for value in cutoffs))
    )
    selected = set(query_ids)
    selected_cases = tuple(
        case for case in cases if not selected or case.query.query_id in selected
    )
    missing_query_ids = selected - {case.query.query_id for case in selected_cases}
    if missing_query_ids:
        raise QACutoffReplayError(
            f"unknown query ids: {sorted(missing_query_ids)[:5]}"
        )
    root = Path(output_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    prompt_profiles: dict[str, dict[str, str]] = {}
    for case in selected_cases:
        source_profiles = prompt_profiles.setdefault(case.source_id, {})
        query_id = case.query.query_id
        profile_id = case.query.evaluation.qa_prompt_profile_id
        previous = source_profiles.get(query_id)
        if previous is not None and previous != profile_id:
            raise QACutoffReplayError(
                f"replay query {query_id!r} has conflicting QA prompt profiles"
            )
        source_profiles[query_id] = profile_id
    prompt_manifest_path = root / "qa-prompt-profiles.json"
    prompt_manifest = {
        "schema_version": 2,
        "profiles_by_source": {
            source_id: dict(sorted(profiles.items()))
            for source_id, profiles in sorted(prompt_profiles.items())
        },
    }
    if prompt_manifest_path.exists():
        existing = _read_json(prompt_manifest_path)
        existing_profiles = existing.get("profiles_by_source")
        if existing.get("schema_version") != 2 or not isinstance(
            existing_profiles, Mapping
        ):
            raise QACutoffReplayError(
                "replay output directory has an incompatible QA prompt profile manifest"
            )
        for source_id, profiles in prompt_profiles.items():
            frozen = existing_profiles.get(source_id)
            if not isinstance(frozen, Mapping):
                raise QACutoffReplayError(
                    "replay output directory contains a different QA prompt "
                    "profile mapping"
                )
            for query_id, profile_id in profiles.items():
                if frozen.get(query_id) != profile_id:
                    raise QACutoffReplayError(
                        "replay output directory contains a different QA prompt "
                        "profile mapping"
                    )
    else:
        _write_json(prompt_manifest_path, prompt_manifest)
    errors_path = root / "task-errors.jsonl"
    lock = threading.Lock()
    completed: Counter[int] = Counter()
    skipped: Counter[int] = Counter()
    failed: Counter[int] = Counter()
    total = len(selected_cases) * len(normalized_cutoffs)
    finished = 0
    source_run_id = selected_cases[0].source_run_id if selected_cases else ""

    def append_error(
        case: ReplayCase,
        cutoff: int,
        attempt: int,
        exc: BaseException,
    ) -> None:
        row = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "source_run_id": source_run_id,
            "query_id": case.query.query_id,
            "cutoff": cutoff,
            "attempt": attempt,
            "error_type": type(exc).__name__,
            "error": str(exc)[:4000],
            "traceback": traceback.format_exc()[-12000:],
        }
        encoded = json.dumps(row, ensure_ascii=False) + "\n"
        with lock:
            with errors_path.open("a", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())

    def execute(case: ReplayCase, cutoff: int) -> tuple[str, int]:
        path = _result_path(root, cutoff, case.query.query_id)
        if (
            _completed_result(
                path,
                cutoff,
                case.query.query_id,
                case.query.evaluation.qa_prompt_profile_id,
                _case_retrieval_hash(case, cutoff),
            )
            is not None
        ):
            return ("skipped", cutoff)
        for attempt in range(1, task_attempts + 1):
            try:
                replayed = _execute_case(
                    case,
                    cutoff,
                    answer_adapter,
                    judge_adapter,
                )
                _write_json(
                    path,
                    {
                        "schema_version": 2,
                        "replay": {
                            "source_run_id": source_run_id,
                            "source_query_execution_sha256": (
                                case.source_query_execution_sha256
                            ),
                            "source_retrieval_sha256": (
                                replayed.source_retrieval_sha256
                            ),
                            "source_history_build_sha256": (
                                case.source_history_build_sha256
                            ),
                            "top_k": cutoff,
                        },
                        "protocol_binding": snapshot_value(
                            replayed.execution.binding
                        ),
                        "answer": snapshot_value(replayed.execution.answer),
                        "answer_raw": replayed.execution.answer_raw,
                        "judge": snapshot_value(replayed.execution.judge),
                        "judge_outputs": list(replayed.execution.judge_outputs),
                        "evaluation": snapshot_value(replayed.evaluation),
                    },
                )
                return ("completed", cutoff)
            except Exception as exc:
                append_error(case, cutoff, attempt, exc)
        return ("failed", cutoff)

    tasks = [
        (case, cutoff)
        for case in selected_cases
        for cutoff in normalized_cutoffs
    ]
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(execute, case, cutoff): (case.query.query_id, cutoff)
            for case, cutoff in tasks
        }
        for future in as_completed(future_map):
            _, cutoff = future_map[future]
            status, _ = future.result()
            with lock:
                if status == "completed":
                    completed[cutoff] += 1
                elif status == "skipped":
                    skipped[cutoff] += 1
                else:
                    failed[cutoff] += 1
                finished += 1
                if finished % 25 == 0 or finished == total:
                    print(
                        json.dumps(
                            {
                                "replayed": finished,
                                "total": total,
                                "completed": dict(sorted(completed.items())),
                                "skipped": dict(sorted(skipped.items())),
                                "failed": dict(sorted(failed.items())),
                            },
                            sort_keys=True,
                        ),
                        flush=True,
                    )

    evaluations: dict[int, tuple[QueryEvaluation, ...]] = {}
    reports: dict[int, Mapping[str, Any]] = {}
    for cutoff in normalized_cutoffs:
        items: list[QueryEvaluation] = []
        for case in selected_cases:
            payload = _completed_result(
                _result_path(root, cutoff, case.query.query_id),
                cutoff,
                case.query.query_id,
                case.query.evaluation.qa_prompt_profile_id,
                _case_retrieval_hash(case, cutoff),
            )
            if payload is not None:
                items.append(_evaluation_from_result(payload))
        evaluations[cutoff] = tuple(items)
        if len(items) != len(selected_cases):
            failed[cutoff] = max(
                failed[cutoff],
                len(selected_cases) - len(items),
            )
            if not allow_partial_report:
                continue
        report = build_evaluation_report(
            items,
            campaign={
                "replay_kind": "qa_cutoff",
                "source_run_id": source_run_id,
                "top_k": cutoff,
            },
            extra={"query_count": len(items), "selected_query_count": len(selected_cases)},
        )
        write_evaluation_report(report, root / f"top{cutoff}")
        reports[cutoff] = report
    summary = {
        "schema_version": 2,
        "source_run_id": source_run_id,
        "cutoffs": {
            str(cutoff): _summary(cutoff, evaluations.get(cutoff, ()))
            for cutoff in normalized_cutoffs
        },
        "reports": {
            str(cutoff): f"top{cutoff}/report.json"
            for cutoff in reports
        },
    }
    _write_json(root / "summary.json", summary)
    outcome = QACutoffReplayOutcome(
        evaluations=evaluations,
        completed=dict(completed),
        skipped=dict(skipped),
        failed=dict(failed),
        reports=reports,
    )
    if outcome.ok and all(
        len(evaluations.get(cutoff, ())) == len(selected_cases)
        for cutoff in normalized_cutoffs
    ):
        (root / "REPLAY_COMPLETE").write_text(
            datetime.now(timezone.utc).isoformat() + "\n",
            encoding="utf-8",
        )
    else:
        (root / "REPLAY_COMPLETE").unlink(missing_ok=True)
    return outcome


__all__ = [
    "QACutoffReplayError",
    "QACutoffReplayOutcome",
    "ReplayCase",
    "load_qa_cutoff_cases",
    "run_qa_cutoff_replay",
]
