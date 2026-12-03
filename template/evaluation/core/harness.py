"""EvalHarness——用真实装配把数据集灌入并跑查询，产出可打分的原始观测。

走 ``MemoryAPI`` 公共面（``write`` / ``recall``），因此评测的是「整体功能」而非
检索层孤件：``write`` 经接入/构建/索引落库，``recall`` 经查询理解/多路召回/融合/
披露返回。``key→unit_id`` 映射在写入时捕获（``write`` 返回本次创建的 ``MemoryUnit``），
使数据集的逻辑相关集能映射到真实 ``unit_id`` 再与召回结果比对。

每个 harness 持有一套独立的内核（``build_kernel``），天然隔离——不同 Config 的对比
跑分各起一套，互不污染。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import perf_counter
from typing import Callable, Dict, List, Optional

from jiuwen_memory.common.type_def import Context
from jiuwen_memory.config.config import Config

from .audit_artifacts import sha256_file, write_json
from ..model_access.common_call import (
    ModelCallContext,
    model_call_boundary,
)
from ..sut.harness import SUTAdapter
from ..sut.observer import ArtifactObserver, snapshot_value
from .types import CaseOutcome, Dataset, MemorySeed, QueryCase


def _metadata_session_ids(metadata: dict[str, str]) -> tuple[str, ...]:
    return tuple(
        item.strip()
        for item in str(metadata.get("answer_session_ids", "")).split(",")
        if item.strip()
    )


class EvalHarness:
    """装配内核 → 灌语料 → 跑查询 → 采集观测。"""

    def __init__(
        self,
        config: Optional[Config] = None,
        artifact_dir: str | Path | None = None,
        *, sut=None,
    ) -> None:
        self._observer = ArtifactObserver() if artifact_dir is not None else None
        self._sut = sut if sut is not None else SUTAdapter(config=config, observer=self._observer)
        self._key2ids: Dict[str, List[str]] = {}
        self._key_sessions: Dict[str, List[str]] = {}
        self._unit_sessions: Dict[str, set[str]] = {}
        self._artifact_dir = Path(artifact_dir) if artifact_dir else None

    @property
    def sut(self) -> SUTAdapter:
        return self._sut

    def hydrate_key2ids(self, payload: dict) -> None:
        self._key2ids = {
            str(key): [str(item) for item in values]
            for key, values in payload.get("key2ids", {}).items()
        }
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
        self._key2ids = {
            str(key): [str(item) for item in values]
            for key, values in key2ids.items()
        }
        self._key_sessions = {
            str(key): [str(item) for item in values]
            for key, values in key_sessions.items()
        }
        self._rebuild_unit_sessions()

    def prepare_seed_provenance(self, seeds: List[MemorySeed]) -> None:
        self._key_sessions = {
            seed.key: ([seed.source_session_id] if seed.source_session_id else [])
            for seed in seeds
        }
        self._rebuild_unit_sessions()

    def _rebuild_unit_sessions(self) -> None:
        self._unit_sessions = {}
        for key, unit_ids in self._key2ids.items():
            for session_id in self._key_sessions.get(key, []):
                for unit_id in unit_ids:
                    self._unit_sessions.setdefault(unit_id, set()).add(session_id)

    def persisted_units(self, scope) -> list[object]:
        return self._list_persisted_units(scope)

    def write_scope_artifacts(
        self,
        scope,
        query_ids: list[str],
        persisted_units: list[object],
        extraction_snapshot: dict | None = None,
    ) -> None:
        self._write_scope_artifacts(
            scope, query_ids, persisted_units, extraction_snapshot
        )

    def ingest(
        self,
        seeds: List[MemorySeed],
        *,
        on_turn: Callable[[MemorySeed, float], None] | None = None,
    ) -> dict[str, float]:
        """逐条写入语料，捕获每个数据集 key 对应的真实 unit_id（可为多条：规约/切分）。"""
        self.prepare_seed_provenance(seeds)
        add_wall_ms = {}
        for seed in seeds:
            seed_context = ModelCallContext.from_environment(
                sample_id=seed.scope.user,
                session_id=seed.source_session_id,
                context_session_ids=(
                    (seed.source_session_id,) if seed.source_session_id else ()
                ),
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
            self._key2ids[seed.key] = [u.id for u in units]
            add_wall_ms[seed.key] = (perf_counter() - started) * 1000
            if on_turn is not None:
                on_turn(seed, add_wall_ms[seed.key])
        self._rebuild_unit_sessions()
        return add_wall_ms

    def run_query(self, case: QueryCase) -> CaseOutcome:
        """执行一次 recall，把相关性标注 key 映射为物理 id，连同轨迹打包为观测。"""
        query_context = ModelCallContext.from_environment(
            sample_id=case.scope.user,
            query_id=case.query_id,
            context_session_ids=(),
            answer_session_ids=_metadata_session_ids(case.metadata),
            metadata=dict(case.metadata),
        )
        with model_call_boundary(query_context):
            execution = self._sut.search(
                case.text,
                Context(case.scope),
                filters=list(case.filters) or None,
                as_of=case.as_of,
                top_k=case.top_k,
                disclosure=case.disclosure,
                query_id=case.query_id,
                sample_id=case.scope.user,
            )
        result = execution.result
        memory_retrieval_e2e_wall_ms = execution.public_wall_ms
        storage_recall_wall_ms = execution.storage_recall_wall_ms
        unit_message_dates: Dict[str, str] = {}
        unit_event_dates: Dict[str, str] = {}
        unit_ids = [item.unit_id for item in result.items if item.unit_id]
        if unit_ids:
            units = self._sut.inspect(unit_ids, case.scope)
            for unit in units:
                temporal = getattr(unit, "temporal", None)
                message_at = getattr(temporal, "t_message", None)
                event_at = getattr(temporal, "t_event", None)
                unit_message_dates[unit.id] = (
                    message_at.isoformat() if message_at else ""
                )
                unit_event_dates[unit.id] = event_at.isoformat() if event_at else ""
        relevant_ids = set()
        relevant_key_unit_ids: Dict[str, List[str]] = {}
        for key in case.relevant_keys:
            unit_ids = list(self._key2ids.get(key, []))
            relevant_ids.update(unit_ids)
        source_keys = case.relevant_source_keys or {
            key: {key} for key in case.relevant_keys
        }
        for source_key, keys in source_keys.items():
            relevant_key_unit_ids[source_key] = [
                unit_id
                for key in keys
                for unit_id in self._key2ids.get(key, [])
            ]
        return CaseOutcome(
            query_id=case.query_id,
            query_text=case.text,
            ranked_unit_ids=[item.unit_id for item in result.items],
            relevant_unit_ids=relevant_ids,
            contents=[item.content for item in result.items],
            # ``context_dates`` remains the effective conversation date for
            # older evaluators: latest t_message first, legacy t_event fallback.
            context_dates=[
                unit_message_dates.get(item.unit_id, "")
                or unit_event_dates.get(item.unit_id, "")
                for item in result.items
            ],
            trajectory=list(result.trajectory),
            context_message_dates=[
                unit_message_dates.get(item.unit_id, "") for item in result.items
            ],
            context_event_dates=[
                unit_event_dates.get(item.unit_id, "") for item in result.items
            ],
            context_session_ids=[
                sorted(self._unit_sessions.get(item.unit_id, set()))
                for item in result.items
            ],
            memory_retrieval_e2e_wall_ms=memory_retrieval_e2e_wall_ms,
            storage_recall_wall_ms=storage_recall_wall_ms,
            expected_answer=case.expected_answer,
            metadata=dict(case.metadata),
            relevant_key_unit_ids=relevant_key_unit_ids,
        )

    def evaluate(self, dataset: Dataset, concurrency: int = 1) -> List[CaseOutcome]:
        """按 scope 隔离执行 write→recall；可并行不同 sample 的 scope。"""
        if concurrency <= 0:
            raise ValueError(f"evaluation concurrency must be positive, got {concurrency}")
        seeds_by_scope: dict[tuple[str, ...], list[MemorySeed]] = {}
        cases_by_scope: dict[tuple[str, ...], list[tuple[int, QueryCase]]] = {}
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
        indexed_cases: list[tuple[int, QueryCase]],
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

    def _list_persisted_units(self, scope) -> list[object]:
        if self._artifact_dir is None:
            return []
        return self._sut.list_units(scope)

    def _write_scope_artifacts(
        self,
        scope,
        query_ids: list[str],
        persisted_units: list[object],
        extraction_snapshot: dict | None = None,
    ) -> None:
        assert self._artifact_dir is not None
        assert self._observer is not None
        if extraction_snapshot is None:
            extraction_observations = self._observer.extraction_observations
        else:
            extractions = extraction_snapshot.get("extractions")
            if not isinstance(extractions, list):
                raise ValueError(
                    "extraction snapshot must contain an extractions array"
                )
            extraction_observations = snapshot_value(extractions)
        retrieval_observations = self._observer.retrieval_observations
        candidate_count = sum(
            len(item["observation"]["candidates"])
            for item in extraction_observations
        )
        memory_unit_count = sum(
            len(item["observation"]["memory_units"])
            for item in extraction_observations
        )
        pre_dedup_path = self._artifact_dir / "pre_dedup_candidates.json"
        persisted_path = self._artifact_dir / "persisted_memory_units.json"
        retrieval_path = self._artifact_dir / "retrieval_audit.json"
        write_json(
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
        write_json(
            persisted_path,
            {
                "schema_version": 1,
                "capture_boundary": "MemoryAPI.list after ingest and before query recall",
                "scope": snapshot_value(scope),
                "count": len(persisted_units),
                "memory_units": snapshot_value(persisted_units),
            },
        )
        write_json(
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
        write_json(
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
    def _scope_key(scope) -> tuple[str, ...]:
        # ``space`` is introduced by the post-9ed Scope API. Keep the
        # evaluation overlay compatible with the current official 9ed commit,
        # where Scope does not expose that field yet.
        return (
            scope.org,
            getattr(scope, "space", ""),
            scope.user,
            scope.agent,
            scope.session,
        )
