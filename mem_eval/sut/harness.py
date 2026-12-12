"""Thin JiuwenMemory adapter and the only private SUT observation boundary."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from inspect import signature
from threading import Lock
from time import perf_counter
from typing import Any

from mem_eval.model_access.common_call import (
    bind_model_call_context,
    current_model_call_context,
)
from mem_eval.sut.observer import ArtifactObserver, StageObservation, snapshot_value

_LOGGER = logging.getLogger(__name__)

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
    """Public search output paired with observer timing and recall snapshots."""

    result: Any
    public_wall_ms: float
    storage_recall_wall_ms: float | None
    storage_recall_call_count: int
    observation: Mapping[str, Any]


@dataclass(frozen=True)
class SUTSearchOptions:
    """Typed search parameters forwarded to ``SUTAdapter.search``."""

    filters: dict[str, Any] | list[Any] | None
    as_of: Any
    top_k: int
    disclosure: Any
    query_id: str
    sample_id: str


def component_configuration(api: Any) -> dict[str, bool | int | str]:
    """Read only allowlisted scalar settings from the actual constructed operators."""
    engine = getattr(api, "_engine", None)
    evolver = getattr(engine, "_evolver", None)
    retriever = getattr(engine, "_retriever", None)
    parser = getattr(retriever, "_parser", None)
    tokenizer = getattr(parser, "_tokenizer", None)
    values: dict[str, bool | int | str] = {}
    checks = (
        ("secondary_rank_enabled", retriever, "_secondary_rank_enabled"),
        ("sanitize_strip_code", parser, "_strip_code_fences"),
        (
            "importance_category_prompt_enabled",
            getattr(evolver, "_extractor", None),
            "_importance_category_prompt_enabled",
        ),
        ("dedup_tier_filter", getattr(evolver, "_dedup", None), "_tier_filter"),
        ("recent_originals_limit", evolver, "_recent_originals_limit"),
        ("tokenizer_jieba_mode", tokenizer, "_mode"),
        ("tokenizer_jieba_hmm", tokenizer, "_hmm"),
    )
    for key, obj, attr in checks:
        value = getattr(obj, attr, None)
        if value is not None and type(value) in (bool, int, str):
            values[key] = value
    return values


def _assemble_api(config: Any) -> Any:
    from jiuwen_memory.api import assemble

    from mem_eval.model_access.sut_integration import install_evaluation_targets

    install_evaluation_targets()
    return assemble(config=config)


class SUTAdapter:
    """Wrap public MemoryAPI calls while centralizing locked-SUT private hooks."""

    def __init__(
        self,
        config: Any | None = None,
        observer: ArtifactObserver | None = None,
    ) -> None:
        self._api = _assemble_api(config)
        self._observer = observer
        # Serializes the temporary storage.recall instrumentation so concurrent searches
        # on this shared MemoryAPI never capture or restore each other's wrapper.
        self._search_lock = Lock()
        self._extraction_context: dict[str, str] = {
            "sample_id": "",
            "stage": "extract",
            "seed_key": "",
            "turn_id": "",
            "history_id": "",
        }
        if observer is not None:
            self._install_extraction_observer(observer)
            self._install_construction_observer(observer)
            self._install_schema_call_observers()

    @property
    def api(self) -> Any:
        return self._api

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(UTC).isoformat(timespec="microseconds")

    def _observe_stage(
        self,
        stage: str,
        record: StageObservation,
        *,
        context: Mapping[str, str] | None = None,
    ) -> None:
        if self._observer is None:
            return
        observed_context = self._extraction_context if context is None else context
        try:
            self._observer.stage_completed(observed_context, stage, record)
        except Exception as exc:
            # Observation must never alter the SUT result.
            _LOGGER.debug("Ignoring stage observer failure for %s: %s", stage, exc)

    @staticmethod
    def security_kwargs(method: Any, identity: Any) -> dict[str, Any]:
        if "security" not in signature(method).parameters:
            return {"identity": identity}
        from jiuwen_memory.common.security import internal_context
        from jiuwen_memory.common.security.authentication.authentication_impl import (
            dev_authenticator,
        )

        return {"security": internal_context(dev_authenticator.DevAuthenticator(actor=identity))}

    def _install_extraction_observer(self, observer: ArtifactObserver) -> None:
        engine = getattr(self._api, "_engine", None)
        evolver = getattr(engine, "_evolver", None)
        extractor = getattr(evolver, "_extractor", None)
        if extractor is None:
            return
        original_build_units = getattr(extractor, "_build_units", None)
        if callable(original_build_units):
            # pylint: disable=protected-access
            extractor._build_units = self._wrap_build_units(observer, original_build_units)
            return

        original_extract = getattr(extractor, "extract", None)
        if not callable(original_extract):
            raise RuntimeError("cannot install MemoryUnit extraction observer")
        extractor.extract = self._wrap_extract(observer, original_extract)

    def _wrap_build_units(self, observer: ArtifactObserver, original: Any) -> Any:
        def observed_build_units(candidates: Any, source_units: Any) -> Any:
            started_at = self._utc_now()
            started = perf_counter()
            memory_units = original(candidates, source_units)
            duration_ms = (perf_counter() - started) * 1000.0
            try:
                observer.extraction_completed(
                    self._extraction_context,
                    {
                        "boundary": "build_units",
                        "candidates": snapshot_value(candidates),
                        "source_units": snapshot_value(source_units),
                        "memory_units": snapshot_value(memory_units),
                    },
                )
            except Exception as exc:
                _LOGGER.debug("Ignoring extraction observer failure: %s", exc)
            self._observe_stage(
                "extract",
                StageObservation(
                    started_at=started_at,
                    duration_ms=duration_ms,
                    input_count=len(candidates),
                    output_count=len(memory_units),
                    detail={"source_unit_count": len(source_units)},
                ),
            )
            return memory_units

        return observed_build_units

    def _wrap_extract(self, observer: ArtifactObserver, original: Any) -> Any:
        def observed_extract(units: Any, *args: Any, **kwargs: Any) -> Any:
            started_at = self._utc_now()
            started = perf_counter()
            memory_units = original(units, *args, **kwargs)
            duration_ms = (perf_counter() - started) * 1000.0
            try:
                observer.extraction_completed(
                    self._extraction_context,
                    {
                        "boundary": "extract",
                        "candidates": snapshot_value(units),
                        "source_units": snapshot_value(units),
                        "memory_units": snapshot_value(memory_units),
                    },
                )
            except Exception as exc:
                _LOGGER.debug("Ignoring extraction observer failure: %s", exc)
            self._observe_stage(
                "extract",
                StageObservation(
                    started_at=started_at,
                    duration_ms=duration_ms,
                    input_count=len(units),
                    output_count=len(memory_units),
                    detail={"source_unit_count": len(units)},
                ),
            )
            return memory_units

        return observed_extract

    def _install_construction_observer(self, observer: ArtifactObserver) -> None:
        del observer
        engine = getattr(self._api, "_engine", None)
        evolver = getattr(engine, "_evolver", None)
        original_dedup = getattr(evolver, "_dedup_batch", None)
        original_persist = getattr(evolver, "_persist", None)
        if evolver is None or not callable(original_dedup) or not callable(original_persist):
            raise RuntimeError("cannot install construction observer boundaries")

        def observed_dedup(candidates: Any) -> Any:
            started_at = self._utc_now()
            started = perf_counter()
            result = original_dedup(candidates)
            created = len(getattr(result, "created_ids", ()) or ())
            updated = len(getattr(result, "updated_ids", ()) or ())
            superseded = len(getattr(result, "superseded_ids", ()) or ())
            self._observe_stage(
                "dedup",
                StageObservation(
                    started_at=started_at,
                    duration_ms=(perf_counter() - started) * 1000.0,
                    input_count=len(candidates),
                    output_count=created + updated + superseded,
                    detail={"created": created, "updated": updated, "superseded": superseded},
                ),
            )
            return result

        def observed_persist(units: Any) -> Any:
            started_at = self._utc_now()
            started = perf_counter()
            result = original_persist(units)
            self._observe_stage(
                "index_write",
                StageObservation(
                    started_at=started_at,
                    duration_ms=(perf_counter() - started) * 1000.0,
                    input_count=len(units),
                    output_count=len(result),
                    detail={"completed": True},
                ),
            )
            return result

        # pylint: disable=protected-access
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
        engine = getattr(self._api, "_engine", None)
        evolver = getattr(engine, "_evolver", None)
        extractor = getattr(evolver, "_extractor", None)
        if not callable(getattr(extractor, "_select_schema", None)):
            return
        targets = (
            (extractor, "_select_schema", "schema.selection"),
            (extractor, "_extract_candidates", "schema.extract"),
            (
                getattr(evolver, "_schema_entity_resolver", None),
                "resolve",
                "schema.entity_resolution",
            ),
            (
                getattr(evolver, "_schema_property_merge_planner", None),
                "plan",
                "schema.property_merge",
            ),
        )
        for component, method, label in targets:
            if component is not None:
                self._observe_schema_calls(component, method, label)

    @staticmethod
    def _observe_schema_calls(component: Any, method: str, label: str) -> None:
        original = getattr(component, method)

        def observed(*args: Any, **kwargs: Any) -> Any:
            context = current_model_call_context()
            tagged = replace(
                context,
                metadata={**context.metadata, "construction_component": label},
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
        occurred_at: Any,
        metadata: Mapping[str, str],
    ) -> Any:
        add_fn = getattr(self._api, "add", None) or self._api.write
        metadata_arg = (
            "system_metadata" if "system_metadata" in signature(add_fn).parameters else "metadata"
        )
        return add_fn(
            content,
            scope,
            tags=list(tags),
            occurred_at=occurred_at,
            **{metadata_arg: dict(metadata)},
            **self.security_kwargs(add_fn, scope),
        )

    def search(
        self,
        query: str,
        context: Any,
        options: SUTSearchOptions,
    ) -> SearchExecution:
        search_fn = getattr(self._api, "search", None) or self._api.recall
        search_security = self.security_kwargs(search_fn, context.scope)
        with self._search_lock:
            return self._instrumented_search(search_fn, search_security, query, context, options)

    def _instrumented_search(
        self,
        search_fn: Any,
        search_security: Mapping[str, Any],
        query: str,
        context: Any,
        options: SUTSearchOptions,
    ) -> SearchExecution:
        engine = getattr(self._api, "_engine", None)
        retriever = getattr(engine, "_retriever", None)
        if retriever is None:
            raise RuntimeError("memory retriever is not initialized")
        storage = retriever.storage
        original_recall = storage.recall
        durations: list[float] = []
        outputs: list[Any] = []

        def timed_recall(*args: Any, **kwargs: Any) -> Any:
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
            result = search_fn(
                query,
                context,
                **search_security,
                filters=options.filters,
                as_of=options.as_of,
                top_k=options.top_k,
                disclosure=options.disclosure,
                with_trajectory=True,
            )
        finally:
            public_wall_ms = (perf_counter() - started) * 1000.0
            storage.recall = original_recall

        storage_ms = sum(durations)
        observation = {
            "query_id": options.query_id,
            "query": query,
            "public_wall_ms": public_wall_ms,
            "storage_recall_wall_ms": storage_ms,
            "storage_recall_call_count": len(outputs),
            "storage_recall_output": outputs[0] if len(outputs) == 1 else outputs,
            "public_result_items": snapshot_value(result.items),
            "trajectory": snapshot_value(result.trajectory),
        }
        self._emit_retrieval_observation(options, result, observation)
        return SearchExecution(
            result=result,
            public_wall_ms=public_wall_ms,
            storage_recall_wall_ms=storage_ms,
            storage_recall_call_count=len(outputs),
            observation=observation,
        )

    def _emit_retrieval_observation(
        self,
        options: SUTSearchOptions,
        result: Any,
        observation: Mapping[str, Any],
    ) -> None:
        if self._observer is None:
            return
        retrieval_context = {
            "sample_id": options.sample_id,
            "stage": "retrieve",
            "query_id": options.query_id,
        }
        try:
            self._observer.retrieval_completed(retrieval_context, observation)
        except Exception as exc:
            _LOGGER.debug("Ignoring retrieval observer failure: %s", exc)
        for step in getattr(result, "trajectory", ()) or ():
            source_stage = str(getattr(step, "stage", ""))
            stage = {"recall": "retrieve", "fuse": "merge"}.get(source_stage, source_stage)
            if not stage:
                continue
            detail = dict(getattr(step, "detail", {}) or {})
            channel = getattr(step, "channel", None)
            if channel is not None:
                detail["channel"] = getattr(channel, "value", str(channel))
            count = int(getattr(step, "candidate_count", 0))
            self._observe_stage(
                stage,
                StageObservation(
                    started_at=self._utc_now(),
                    duration_ms=max(0.0, float(getattr(step, "cost_ms", 0.0))),
                    input_count=count,
                    output_count=count,
                    detail={**detail, "source": "sut_trajectory"},
                ),
                context=retrieval_context,
            )

    def inspect(self, unit_ids: list[str], scope: Any) -> Any:
        return self._api.inspect(
            unit_ids,
            scope,
            **self.security_kwargs(self._api.inspect, scope),
        )

    def list_units(self, scope: Any) -> list[Any]:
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


__all__ = [
    "ADAPTER_CONTRACT_VERSION",
    "PRIVATE_BOUNDARIES",
    "SUTAdapter",
    "SUTSearchOptions",
    "SearchExecution",
    "component_configuration",
]
