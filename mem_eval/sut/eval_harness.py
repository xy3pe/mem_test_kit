"""Evaluation harness ingesting dataset seeds, executing queries, and writing audit artifacts."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from time import perf_counter
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.dataset_types import (
    CaseOutcome,
    Dataset,
    DatasetQueryCase,
    MemorySeed,
)
from mem_eval.common.hashing import sha256_file
from mem_eval.model_access.common_call import ModelCallContext, model_call_boundary
from mem_eval.sut.harness import SUTAdapter, SUTSearchOptions
from mem_eval.sut.observer import ArtifactObserver, snapshot_value


def _metadata_session_ids(metadata: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(
        item.strip()
        for item in str(metadata.get("answer_session_ids", "")).split(",")
        if item.strip()
    )


@dataclass(frozen=True)
class _FallbackContext:
    scope: Any


def _make_search_context(scope: Any) -> Any:
    try:
        from jiuwen_memory.common.type_def import Context

        return Context(scope)
    except ImportError:
        return _FallbackContext(scope=scope)


class EvalHarness:
    """Ingest corpus seeds, execute retrieval queries, and emit observer audit artifacts."""

    def __init__(
        self,
        config: Any | None = None,
        artifact_dir: str | Path | None = None,
        *,
        sut: Any | None = None,
    ) -> None:
        self._observer = ArtifactObserver() if artifact_dir is not None else None
        self._sut = sut if sut is not None else SUTAdapter(config=config, observer=self._observer)
        self._key2ids: dict[str, list[str]] = {}
        self._key_sessions: dict[str, list[str]] = {}
        self._unit_sessions: dict[str, set[str]] = {}
        self._state_lock = RLock()
        self._artifact_dir = Path(artifact_dir) if artifact_dir else None

    @property
    def sut(self) -> Any:
        return self._sut

    def hydrate_key2ids(self, payload: Mapping[str, Any]) -> None:
        key2ids = {
            str(key): [str(item) for item in values]
            for key, values in payload.get("key2ids", {}).items()
        }
        with self._state_lock:
            self._key2ids = key2ids
            self._rebuild_unit_sessions()

    def hydrate_history_state(
        self,
        *,
        key2ids: dict[str, list[str]],
        key_sessions: dict[str, list[str]],
    ) -> None:
        """Restore stable evidence provenance for an existing memory store."""
        if not isinstance(key2ids, dict) or not isinstance(key_sessions, dict):
            raise ValueError("key2ids and key_sessions must be dictionaries")
        restored_ids = {str(key): [str(item) for item in values] for key, values in key2ids.items()}
        restored_sessions = {
            str(key): [str(item) for item in values] for key, values in key_sessions.items()
        }
        with self._state_lock:
            self._key2ids = restored_ids
            self._key_sessions = restored_sessions
            self._rebuild_unit_sessions()

    @staticmethod
    def _seed_sessions(seeds: Sequence[MemorySeed]) -> dict[str, list[str]]:
        return {
            seed.key: ([seed.source_session_id] if seed.source_session_id else []) for seed in seeds
        }

    def prepare_seed_provenance(self, seeds: Sequence[MemorySeed]) -> None:
        """Replace session provenance with ``seeds`` (single-scope formal resume path)."""
        sessions = self._seed_sessions(seeds)
        with self._state_lock:
            self._key_sessions = sessions
            self._rebuild_unit_sessions()

    def _rebuild_unit_sessions(self) -> None:
        with self._state_lock:
            rebuilt: dict[str, set[str]] = {}
            for key, unit_ids in self._key2ids.items():
                for session_id in self._key_sessions.get(key, []):
                    for unit_id in unit_ids:
                        rebuilt.setdefault(unit_id, set()).add(session_id)
            self._unit_sessions = rebuilt

    def _link_unit_sessions(self, keys: Sequence[str]) -> None:
        """Incrementally map units of ``keys`` to their sessions without touching other scopes."""
        with self._state_lock:
            for key in keys:
                for session_id in self._key_sessions.get(key, []):
                    for unit_id in self._key2ids.get(key, []):
                        self._unit_sessions.setdefault(unit_id, set()).add(session_id)

    def persisted_units(self, scope: Any) -> list[object]:
        return self._list_persisted_units(scope)

    def write_scope_artifacts(
        self,
        scope: Any,
        query_ids: list[str],
        persisted_units: list[object],
        extraction_snapshot: dict[str, Any] | None = None,
    ) -> None:
        self._write_scope_artifacts(scope, query_ids, persisted_units, extraction_snapshot)

    def ingest(
        self,
        seeds: Sequence[MemorySeed],
        *,
        on_turn: Callable[[MemorySeed, float], None] | None = None,
    ) -> dict[str, float]:
        """Ingest seeds sequentially while recording logical key -> physical unit_id mappings.

        Provenance is merged per seed key (never replaced) so concurrent scopes sharing
        this harness cannot erase each other's session or unit mappings.
        """
        with self._state_lock:
            self._key_sessions.update(self._seed_sessions(seeds))
        add_wall_ms: dict[str, float] = {}
        for seed in seeds:
            seed_context = ModelCallContext.from_environment(
                sample_id=seed.scope.user,
                session_id=seed.source_session_id,
                context_session_ids=((seed.source_session_id,) if seed.source_session_id else ()),
                answer_session_ids=seed.answer_session_ids,
                seed_key=seed.key,
                metadata={"question_type": seed.question_type},
            )
            self._sut.set_extraction_context(seed.scope.user, seed.key)
            started = perf_counter()
            with model_call_boundary(seed_context):
                units = self._sut.add(
                    seed.content,
                    seed.scope,
                    tags=seed.tags,
                    occurred_at=seed.occurred_at,
                    metadata=seed.metadata,
                )
            with self._state_lock:
                self._key2ids[seed.key] = [u.id for u in units]
            add_wall_ms[seed.key] = (perf_counter() - started) * 1000
            if on_turn is not None:
                on_turn(seed, add_wall_ms[seed.key])
        self._link_unit_sessions([seed.key for seed in seeds])
        return add_wall_ms

    def run_query(self, case: DatasetQueryCase) -> CaseOutcome:
        """Execute one query recall, resolve temporal metadata, and assemble ``CaseOutcome``."""
        query_context = ModelCallContext.from_environment(
            sample_id=case.scope.user,
            query_id=case.query_id,
            context_session_ids=(),
            answer_session_ids=_metadata_session_ids(case.metadata),
            metadata=dict(case.metadata),
        )
        options = SUTSearchOptions(
            filters=list(case.filters) or None,
            as_of=case.as_of,
            top_k=case.top_k,
            disclosure=case.disclosure,
            query_id=case.query_id,
            sample_id=case.scope.user,
        )
        with model_call_boundary(query_context):
            execution = self._sut.search(case.text, _make_search_context(case.scope), options)
        result = execution.result
        unit_message_dates, unit_event_dates = self._inspect_temporal_dates(result, case.scope)
        relevant_ids, relevant_key_unit_ids = self._resolve_relevance(case)
        with self._state_lock:
            context_session_ids = [
                sorted(self._unit_sessions.get(item.unit_id, set())) for item in result.items
            ]
        return CaseOutcome(
            query_id=case.query_id,
            query_text=case.text,
            ranked_unit_ids=[item.unit_id for item in result.items],
            relevant_unit_ids=relevant_ids,
            contents=[item.content for item in result.items],
            context_dates=[
                unit_message_dates.get(item.unit_id, "") or unit_event_dates.get(item.unit_id, "")
                for item in result.items
            ],
            trajectory=list(result.trajectory),
            context_message_dates=[
                unit_message_dates.get(item.unit_id, "") for item in result.items
            ],
            context_event_dates=[unit_event_dates.get(item.unit_id, "") for item in result.items],
            context_session_ids=context_session_ids,
            memory_retrieval_e2e_wall_ms=execution.public_wall_ms,
            storage_recall_wall_ms=float(execution.storage_recall_wall_ms or 0.0),
            expected_answer=case.expected_answer,
            metadata=dict(case.metadata),
            relevant_key_unit_ids=relevant_key_unit_ids,
        )

    def _inspect_temporal_dates(
        self,
        result: Any,
        scope: Any,
    ) -> tuple[dict[str, str], dict[str, str]]:
        unit_message_dates: dict[str, str] = {}
        unit_event_dates: dict[str, str] = {}
        unit_ids = [item.unit_id for item in result.items if item.unit_id]
        if not unit_ids:
            return unit_message_dates, unit_event_dates
        for unit in self._sut.inspect(unit_ids, scope):
            temporal = getattr(unit, "temporal", None)
            message_at = getattr(temporal, "t_message", None)
            event_at = getattr(temporal, "t_event", None)
            unit_message_dates[unit.id] = message_at.isoformat() if message_at else ""
            unit_event_dates[unit.id] = event_at.isoformat() if event_at else ""
        return unit_message_dates, unit_event_dates

    def _resolve_relevance(
        self,
        case: DatasetQueryCase,
    ) -> tuple[set[str], dict[str, list[str]]]:
        relevant_ids: set[str] = set()
        source_keys = case.relevant_source_keys or {key: {key} for key in case.relevant_keys}
        with self._state_lock:
            for key in case.relevant_keys:
                relevant_ids.update(self._key2ids.get(key, []))
            relevant_key_unit_ids = {
                source_key: [unit_id for key in keys for unit_id in self._key2ids.get(key, [])]
                for source_key, keys in source_keys.items()
            }
        return relevant_ids, relevant_key_unit_ids

    def evaluate(self, dataset: Dataset, concurrency: int = 1) -> list[CaseOutcome]:
        """Run isolated per-scope ingest + query evaluation with optional thread parallelism."""
        if concurrency <= 0:
            raise ValueError(f"evaluation concurrency must be positive, got {concurrency}")
        seeds_by_scope: dict[tuple[str, ...], list[MemorySeed]] = {}
        cases_by_scope: dict[tuple[str, ...], list[tuple[int, DatasetQueryCase]]] = {}
        for seed in dataset.seeds():
            seeds_by_scope.setdefault(self._scope_key(seed.scope), []).append(seed)
        for index, case in enumerate(dataset.queries()):
            cases_by_scope.setdefault(self._scope_key(case.scope), []).append((index, case))

        jobs = [
            (seeds_by_scope.get(scope_key, []), indexed_cases)
            for scope_key, indexed_cases in cases_by_scope.items()
        ]
        if self._artifact_dir is not None and len(jobs) != 1:
            raise ValueError("--artifact-dir requires exactly one isolated sample scope")
        if concurrency == 1:
            indexed_outcomes = [
                result
                for seeds, indexed_cases in jobs
                for result in self._evaluate_scope(seeds, indexed_cases)
            ]
        else:
            indexed_outcomes = []
            with ThreadPoolExecutor(
                max_workers=concurrency,
                thread_name_prefix="memory-eval",
            ) as executor:
                futures = [
                    executor.submit(self._evaluate_scope, seeds, indexed_cases)
                    for seeds, indexed_cases in jobs
                ]
                for future in as_completed(futures):
                    indexed_outcomes.extend(future.result())
        return [outcome for _, outcome in sorted(indexed_outcomes, key=lambda item: item[0])]

    def _evaluate_scope(
        self,
        seeds: list[MemorySeed],
        indexed_cases: list[tuple[int, DatasetQueryCase]],
    ) -> list[tuple[int, CaseOutcome]]:
        self.ingest(seeds)
        persisted_units = self._list_persisted_units(indexed_cases[0][1].scope)
        results = [(index, self.run_query(case)) for index, case in indexed_cases]
        if self._artifact_dir is not None:
            self._write_scope_artifacts(
                indexed_cases[0][1].scope,
                [case.query_id for _, case in indexed_cases],
                persisted_units,
            )
        return results

    def _list_persisted_units(self, scope: Any) -> list[object]:
        if self._artifact_dir is None:
            return []
        return list(self._sut.list_units(scope))

    def _write_scope_artifacts(
        self,
        scope: Any,
        query_ids: list[str],
        persisted_units: list[object],
        extraction_snapshot: dict[str, Any] | None = None,
    ) -> None:
        if self._artifact_dir is None or self._observer is None:
            raise RuntimeError("artifact_dir and observer are required to write scope artifacts")
        if extraction_snapshot is None:
            extraction_observations = self._observer.extraction_observations
        else:
            extractions = extraction_snapshot.get("extractions")
            if not isinstance(extractions, list):
                raise ValueError("extraction snapshot must contain an extractions array")
            extraction_observations = snapshot_value(extractions)
        retrieval_observations = self._observer.retrieval_observations
        candidate_count = sum(
            len(item["observation"]["candidates"]) for item in extraction_observations
        )
        memory_unit_count = sum(
            len(item["observation"]["memory_units"]) for item in extraction_observations
        )
        pre_dedup_path = self._artifact_dir / "pre_dedup_candidates.json"
        persisted_path = self._artifact_dir / "persisted_memory_units.json"
        retrieval_path = self._artifact_dir / "retrieval_audit.json"
        atomic_write_json(
            pre_dedup_path,
            {
                "schema_version": 1,
                "capture_boundary": (
                    "ExtractorImpl._build_units input candidates and output MemoryUnits "
                    "before OrchestratingEvolver dedup"
                ),
                "candidate_count": candidate_count,
                "memory_unit_count": memory_unit_count,
                "calls": extraction_observations,
            },
        )
        atomic_write_json(
            persisted_path,
            {
                "schema_version": 1,
                "capture_boundary": "MemoryAPI.list after ingest and before query recall",
                "scope": snapshot_value(scope),
                "count": len(persisted_units),
                "memory_units": snapshot_value(persisted_units),
            },
        )
        atomic_write_json(
            retrieval_path,
            {
                "schema_version": 1,
                "capture_boundary": (
                    "single PipelineRetriever storage.recall output plus final public result"
                ),
                "queries": retrieval_observations,
            },
        )
        files = (pre_dedup_path, persisted_path, retrieval_path)
        atomic_write_json(
            self._artifact_dir / "artifact_manifest.json",
            {
                "schema_version": 1,
                "query_ids": query_ids,
                "pre_dedup_candidate_count": candidate_count,
                "pre_dedup_memory_unit_count": memory_unit_count,
                "persisted_memory_unit_count": len(persisted_units),
                "storage_recall_call_count": sum(
                    item["observation"]["storage_recall_call_count"]
                    for item in retrieval_observations
                ),
                "files": {
                    path.name: {
                        "bytes": path.stat().st_size,
                        "sha256": sha256_file(path),
                    }
                    for path in files
                },
            },
        )

    @staticmethod
    def _scope_key(scope: Any) -> tuple[str, ...]:
        return (
            scope.org,
            getattr(scope, "space", ""),
            scope.user,
            scope.agent,
            scope.session,
        )


__all__ = ["EvalHarness"]
