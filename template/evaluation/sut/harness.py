"""Thin JiuwenMemory adapter and the only private SUT observation boundary."""

from __future__ import annotations

from dataclasses import dataclass
from inspect import signature
from time import perf_counter
from typing import Any, Mapping, Optional

from jiuwen_memory.api.memory_api_impl import build_kernel
from jiuwen_memory.common.type_def import Context
from jiuwen_memory.config.config import Config

try:
    from jiuwen_memory.common.security.legacy import legacy_request_context
except ImportError:
    legacy_request_context = None

from ..model_access.sut_integration import install_evaluation_targets

from .no_source import assert_no_source, no_source_extraction
from .observer import ArtifactObserver, snapshot_value


ADAPTER_CONTRACT_VERSION = "1"
PRIVATE_BOUNDARIES = (
    "MemoryAPI._engine._evolver._extractor._build_units",
    "MemoryAPI._engine._retriever.storage.recall",
)


@dataclass(frozen=True)
class SearchExecution:
    result: Any
    public_wall_ms: float
    storage_recall_wall_ms: float
    storage_recall_call_count: int
    observation: Mapping[str, Any]


class SUTAdapter:
    """Wrap public MemoryAPI calls while centralizing locked-SUT private hooks."""

    def __init__(
        self,
        config: Optional[Config] = None,
        observer: ArtifactObserver | None = None,
    ) -> None:
        install_evaluation_targets()
        self._kernel = build_kernel(config=config)
        self._api = self._kernel.api
        self._observer = observer
        self._extraction_context: dict[str, str] = {
            "sample_id": "",
            "stage": "extract",
            "seed_key": "",
        }
        if observer is not None:
            self._install_extraction_observer()

    @property
    def kernel(self) -> Any:
        return self._kernel

    @property
    def api(self) -> Any:
        return self._api

    @staticmethod
    def security_kwargs(method, identity) -> dict:
        if "security" not in signature(method).parameters:
            return {"identity": identity}
        if legacy_request_context is None:
            raise RuntimeError(
                "Mem2.0 requires security= but legacy_request_context is unavailable"
            )
        return {"security": legacy_request_context(identity)}

    def _install_extraction_observer(self) -> None:
        assert self._observer is not None
        engine = getattr(self._api, "_engine", None)
        evolver = getattr(engine, "_evolver", None)
        extractor = getattr(evolver, "_extractor", None)
        original_build_units = getattr(extractor, "_build_units", None)
        if not callable(original_build_units):
            raise RuntimeError("cannot install pre-dedup MemoryUnit observer")

        def observed_build_units(candidates, source_units):
            memory_units = original_build_units(candidates, source_units)
            self._observer.extraction_completed(
                self._extraction_context,
                {
                    "candidates": snapshot_value(candidates),
                    "source_units": snapshot_value(source_units),
                    "memory_units": snapshot_value(memory_units),
                },
            )
            return memory_units

        extractor._build_units = observed_build_units

    def set_extraction_context(self, sample_id: str, seed_key: str) -> None:
        self._extraction_context = {
            "sample_id": sample_id,
            "stage": "extract",
            "seed_key": seed_key,
        }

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
        filters: list | None,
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
        if len(durations) != 1:
            raise RuntimeError(
                f"expected exactly one storage recall call, got {len(durations)}"
            )
        observation = {
            "query_id": query_id,
            "query": query,
            "public_wall_ms": public_wall_ms,
            "storage_recall_wall_ms": durations[0],
            "storage_recall_call_count": len(outputs),
            "storage_recall_output": outputs[0],
            "public_result_items": snapshot_value(result.items),
            "trajectory": snapshot_value(result.trajectory),
        }
        if self._observer is not None:
            self._observer.retrieval_completed(
                {"sample_id": sample_id, "stage": "retrieve", "query_id": query_id},
                observation,
            )
        return SearchExecution(
            result=result,
            public_wall_ms=public_wall_ms,
            storage_recall_wall_ms=durations[0],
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

    @staticmethod
    def no_source_extraction():
        return no_source_extraction()

    def assert_no_source(self, scope: Any, returned_units: list[Any]) -> None:
        assert_no_source(self._kernel, scope, returned_units)

    def provenance(self) -> Mapping[str, Any]:
        return {
            "sut_commit": getattr(self._kernel, "commit", ""),
            "adapter_contract_version": ADAPTER_CONTRACT_VERSION,
            "private_boundaries": list(PRIVATE_BOUNDARIES),
        }
