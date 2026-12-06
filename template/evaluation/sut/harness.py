"""Thin JiuwenMemory adapter and the only private SUT observation boundary."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from inspect import signature
from time import perf_counter
from typing import Any, Mapping, Optional

from jiuwen_memory.api import assemble
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.authentication.authentication_impl.dev_authenticator import (
    DevAuthenticator,
)
from jiuwen_memory.common.type_def import Context
from jiuwen_memory.config.config import Config

from ..model_access.sut_integration import install_evaluation_targets
from ..model_access.common_call import bind_model_call_context, current_model_call_context

from .observer import ArtifactObserver, snapshot_value


ADAPTER_CONTRACT_VERSION = "3"
PRIVATE_BOUNDARIES = (
    "MemoryAPI._engine._evolver._extractor._build_units",
    "MemoryAPI._engine._evolver._extractor.extract",
    "MemoryAPI._engine._evolver._dedup_batch",
    "MemoryAPI._engine._evolver._persist",
    "MemoryAPI._engine._retriever.storage.recall",
)


@dataclass(frozen=True)
class SearchExecution:
    result: Any
    public_wall_ms: float
    storage_recall_wall_ms: float | None
    storage_recall_call_count: int
    observation: Mapping[str, Any]


def component_configuration(api):
    """Read only allowlisted scalar settings from the actual constructed operators."""
    engine = getattr(api, "_engine", None)
    evolver = getattr(engine, "_evolver", None)
    retriever = getattr(engine, "_retriever", None)
    parser = getattr(retriever, "_parser", None)
    tokenizer = getattr(parser, "_tokenizer", None)
    values = {}
    for key, obj, attr in (
        ("secondary_rank_enabled", retriever, "_secondary_rank_enabled"),
        ("sanitize_strip_code", parser, "_strip_code_fences"),
        ("importance_category_prompt_enabled", getattr(evolver, "_extractor", None), "_importance_category_prompt_enabled"),
        ("dedup_tier_filter", getattr(evolver, "_dedup", None), "_tier_filter"),
        ("recent_originals_limit", evolver, "_recent_originals_limit"),
        ("tokenizer_jieba_mode", tokenizer, "_mode"), ("tokenizer_jieba_hmm", tokenizer, "_hmm"),
    ):
        value = getattr(obj, attr, None)
        if type(value) in (bool, int, str):
            values[key] = value
    return values


class SUTAdapter:
    """Wrap public MemoryAPI calls while centralizing locked-SUT private hooks."""

    def __init__(
        self,
        config: Optional[Config] = None,
        observer: ArtifactObserver | None = None,
    ) -> None:
        install_evaluation_targets()
        self._api = assemble(config=config)
        self._observer = observer
        self._extraction_context: dict[str, str] = {
            "sample_id": "",
            "stage": "extract",
            "seed_key": "",
            "turn_id": "",
            "history_id": "",
        }
        if observer is not None:
            self._install_extraction_observer()
            self._install_construction_observer()
            self._install_schema_call_observers()

    @property
    def api(self) -> Any:
        return self._api

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")

    def _observe_stage(
        self,
        stage: str,
        *,
        context: Mapping[str, str] | None = None,
        started_at: str,
        duration_ms: float,
        input_count: int,
        output_count: int,
        detail: Mapping[str, Any],
    ) -> None:
        if self._observer is None:
            return
        observed_context = self._extraction_context if context is None else context
        try:
            self._observer.stage_completed(
                observed_context,
                stage,
                started_at=started_at,
                duration_ms=duration_ms,
                input_count=input_count,
                output_count=output_count,
                detail=detail,
            )
        except Exception:
            # Observation must never alter the SUT result.
            return

    @staticmethod
    def security_kwargs(method, identity) -> dict:
        if "security" not in signature(method).parameters:
            return {"identity": identity}
        return {"security": internal_context(DevAuthenticator(actor=identity))}

    def _install_extraction_observer(self) -> None:
        assert self._observer is not None
        engine = getattr(self._api, "_engine", None)
        evolver = getattr(engine, "_evolver", None)
        extractor = getattr(evolver, "_extractor", None)
        original_build_units = getattr(extractor, "_build_units", None)
        if callable(original_build_units):
            def observed_build_units(candidates, source_units):
                started_at = self._utc_now()
                started = perf_counter()
                memory_units = original_build_units(candidates, source_units)
                duration_ms = (perf_counter() - started) * 1000.0
                try:
                    self._observer.extraction_completed(
                        self._extraction_context,
                        {
                            "boundary": "build_units",
                            "candidates": snapshot_value(candidates),
                            "source_units": snapshot_value(source_units),
                            "memory_units": snapshot_value(memory_units),
                        },
                    )
                except Exception:
                    pass
                self._observe_stage(
                    "extract",
                    started_at=started_at,
                    duration_ms=duration_ms,
                    input_count=len(candidates),
                    output_count=len(memory_units),
                    detail={"source_unit_count": len(source_units)},
                )
                return memory_units

            extractor._build_units = observed_build_units
            return

        original_extract = getattr(extractor, "extract", None)
        if not callable(original_extract):
            raise RuntimeError("cannot install MemoryUnit extraction observer")

        def observed_extract(units, *args, **kwargs):
            started_at = self._utc_now()
            started = perf_counter()
            memory_units = original_extract(units, *args, **kwargs)
            duration_ms = (perf_counter() - started) * 1000.0
            try:
                self._observer.extraction_completed(
                    self._extraction_context,
                    {
                        "boundary": "extract",
                        "candidates": snapshot_value(units),
                        "source_units": snapshot_value(units),
                        "memory_units": snapshot_value(memory_units),
                    },
                )
            except Exception:
                pass
            self._observe_stage(
                "extract",
                started_at=started_at,
                duration_ms=duration_ms,
                input_count=len(units),
                output_count=len(memory_units),
                detail={"source_unit_count": len(units)},
            )
            return memory_units

        extractor.extract = observed_extract

    def _install_construction_observer(self) -> None:
        assert self._observer is not None
        engine = getattr(self._api, "_engine", None)
        evolver = getattr(engine, "_evolver", None)
        original_dedup = getattr(evolver, "_dedup_batch", None)
        original_persist = getattr(evolver, "_persist", None)
        if not callable(original_dedup) or not callable(original_persist):
            raise RuntimeError("cannot install construction observer boundaries")

        def observed_dedup(candidates):
            started_at = self._utc_now()
            started = perf_counter()
            result = original_dedup(candidates)
            created = len(getattr(result, "created_ids", ()) or ())
            updated = len(getattr(result, "updated_ids", ()) or ())
            superseded = len(getattr(result, "superseded_ids", ()) or ())
            self._observe_stage(
                "dedup",
                started_at=started_at,
                duration_ms=(perf_counter() - started) * 1000.0,
                input_count=len(candidates),
                output_count=created + updated + superseded,
                detail={
                    "created": created,
                    "updated": updated,
                    "superseded": superseded,
                },
            )
            return result

        def observed_persist(units):
            started_at = self._utc_now()
            started = perf_counter()
            result = original_persist(units)
            self._observe_stage(
                "index_write",
                started_at=started_at,
                duration_ms=(perf_counter() - started) * 1000.0,
                input_count=len(units),
                output_count=len(result),
                detail={"completed": True},
            )
            return result

        evolver._dedup_batch = observed_dedup
        evolver._persist = observed_persist

    def set_extraction_context(
        self,
        sample_id: str,
        seed_key: str,
        *,
        turn_id: str = "",
        history_id: str = "",
    ) -> None:
        self._extraction_context = {
            "sample_id": sample_id,
            "stage": "extract",
            "seed_key": seed_key,
            "turn_id": turn_id,
            "history_id": history_id,
        }

    def _install_schema_call_observers(self) -> None:
        evolver = self._api._engine._evolver
        extractor = getattr(evolver, "_extractor", None)
        if not callable(getattr(extractor, "_select_schema", None)):
            return
        for component, method, label in (
            (extractor, "_select_schema", "schema.selection"),
            (extractor, "_extract_candidates", "schema.extract"),
            (getattr(evolver, "_schema_entity_resolver", None), "resolve", "schema.entity_resolution"),
            (getattr(evolver, "_schema_property_merge_planner", None), "plan", "schema.property_merge"),
        ):
            if component is not None:
                self._observe_schema_calls(component, method, label)

    @staticmethod
    def _observe_schema_calls(component: Any, method: str, label: str) -> None:
        original = getattr(component, method)

        def observed(*args, **kwargs):
            context = current_model_call_context()
            tagged = replace(
                context, metadata={**context.metadata, "construction_component": label}
            )
            with bind_model_call_context(tagged):
                return original(*args, **kwargs)

        setattr(component, method, observed)

    def add(
        self,
        content: str,
        scope: Any,
        *,
        tags: list[str],
        occurred_at,
        metadata: Mapping[str, str],
    ):
        add = getattr(self._api, "add", None) or getattr(self._api, "write")
        metadata_arg = (
            "system_metadata"
            if "system_metadata" in signature(add).parameters
            else "metadata"
        )
        return add(
            content,
            scope,
            tags=list(tags),
            occurred_at=occurred_at,
            **{metadata_arg: dict(metadata)},
            **self.security_kwargs(add, scope),
        )

    def search(
        self,
        query: str,
        context: Context,
        *,
        filters: dict | list | None,
        as_of,
        top_k: int,
        disclosure,
        query_id: str,
        sample_id: str,
    ) -> SearchExecution:
        search = getattr(self._api, "search", None) or getattr(self._api, "recall")
        search_security = self.security_kwargs(search, context.scope)
        retriever = self._api._engine._retriever
        storage = retriever.storage
        original_recall = storage.recall
        durations: list[float] = []
        outputs: list[Any] = []

        def timed_recall(*args, **kwargs):
            started = perf_counter()
            try:
                output = original_recall(*args, **kwargs)
                outputs.append(snapshot_value(output))
                return output
            finally:
                durations.append((perf_counter() - started) * 1000.0)

        storage.recall = timed_recall
        started = perf_counter()
        try:
            result = search(
                query,
                context,
                **search_security,
                filters=filters,
                as_of=as_of,
                top_k=top_k,
                disclosure=disclosure,
                with_trajectory=True,
            )
        finally:
            public_wall_ms = (perf_counter() - started) * 1000.0
            storage.recall = original_recall
        storage_ms = sum(durations)
        observation = {
            "query_id": query_id,
            "query": query,
            "public_wall_ms": public_wall_ms,
            "storage_recall_wall_ms": storage_ms,
            "storage_recall_call_count": len(outputs),
            "storage_recall_output": outputs[0] if len(outputs) == 1 else outputs,
            "public_result_items": snapshot_value(result.items),
            "trajectory": snapshot_value(result.trajectory),
        }
        if self._observer is not None:
            retrieval_context = {
                "sample_id": sample_id,
                "stage": "retrieve",
                "query_id": query_id,
            }
            try:
                self._observer.retrieval_completed(retrieval_context, observation)
            except Exception:
                pass
            for step in getattr(result, "trajectory", ()) or ():
                source_stage = str(getattr(step, "stage", ""))
                stage = {
                    "recall": "retrieve",
                    "fuse": "merge",
                }.get(source_stage, source_stage)
                if not stage:
                    continue
                detail = dict(getattr(step, "detail", {}) or {})
                channel = getattr(step, "channel", None)
                if channel is not None:
                    detail["channel"] = getattr(channel, "value", str(channel))
                self._observe_stage(
                    stage,
                    context=retrieval_context,
                    started_at=self._utc_now(),
                    duration_ms=max(0.0, float(getattr(step, "cost_ms", 0.0))),
                    input_count=int(getattr(step, "candidate_count", 0)),
                    output_count=int(getattr(step, "candidate_count", 0)),
                    detail={**detail, "source": "sut_trajectory"},
                )
        return SearchExecution(
            result=result,
            public_wall_ms=public_wall_ms,
            storage_recall_wall_ms=storage_ms,
            storage_recall_call_count=len(outputs),
            observation=observation,
        )

    def inspect(self, unit_ids: list[str], scope: Any):
        return self._api.inspect(
            unit_ids,
            scope,
            **self.security_kwargs(self._api.inspect, scope),
        )

    def list_units(self, scope: Any):
        offset = 0
        page_size = 100
        units: list[Any] = []
        expected_count: int | None = None
        while expected_count is None or offset < expected_count:
            page = self._api.list(
                scope,
                **self.security_kwargs(self._api.list, scope),
                offset=offset,
                limit=page_size,
            )
            items = list(page.items)
            expected_count = int(page.count)
            units.extend(items)
            offset += len(items)
            if not items:
                break
        if expected_count is None or len(units) != expected_count:
            raise RuntimeError(
                f"persisted MemoryUnit pagination mismatch: got {len(units)}, "
                f"expected {expected_count}"
            )
        return units

    def provenance(self) -> Mapping[str, Any]:
        return {
            "sut_commit": os.getenv("SUT_COMMIT", ""),
            "component_configuration": component_configuration(self._api),
            "adapter_contract_version": ADAPTER_CONTRACT_VERSION,
            "private_boundaries": list(PRIVATE_BOUNDARIES),
        }
