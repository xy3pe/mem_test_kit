"""Evaluation-only evolver wiring that separates dedup and merge stages."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.type_def import ChatMessage, DedupDecision, MemoryUnit
from jiuwen_memory.construction.abstractor import AbstractorProducer
from jiuwen_memory.construction.associator import AssociatorProducer
from jiuwen_memory.construction.dedup import DedupProducer
from jiuwen_memory.construction.evolver import EvolverProducer
from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
    OrchestratingEvolver,
    _resolve_message_store,
)
from jiuwen_memory.construction.extractor import ExtractorProducer
from jiuwen_memory.construction.index_builder import IndexBuilderProducer
from jiuwen_memory.construction.layer_annotator import LayerAnnotatorProducer
from jiuwen_memory.construction.router import optional_router
from jiuwen_memory.storage.store_manager import StoreManagerProducer

from mem_eval.model_access.common_call import ContentPolicyRejected, content_policy_was_blocked

_ACTIVE_LLM: ContextVar[LLM | None] = ContextVar("evaluation_evolver_llm", default=None)


class StageRoutingLLM:
    """A single LLM dependency whose implementation is selected explicitly by caller."""

    def __init__(
        self,
        dedup_single_llm: LLM,
        dedup_batch_llm: LLM,
        merge_llm: LLM,
    ) -> None:
        self._dedup_single_llm = dedup_single_llm
        self._dedup_batch_llm = dedup_batch_llm
        self._merge_llm = merge_llm

    def plugin_type(self) -> Any:
        return self._dedup_single_llm.plugin_type()

    @staticmethod
    def health() -> None:
        return None

    @staticmethod
    def chat(messages: list[ChatMessage], **options: object) -> str:
        if content_policy_was_blocked():
            raise ContentPolicyRejected("sample is already blocked by upstream content policy")
        target = _ACTIVE_LLM.get()
        if target is None:
            raise RuntimeError("evolver LLM stage was not set by the evaluation adapter")
        return target.chat(messages, **options)


class EvaluationEvolver(OrchestratingEvolver):
    """OrchestratingEvolver subclass routing dedup.single, dedup.batch, and merge explicitly."""

    def __init__(
        self,
        *args: Any,
        dedup_single_llm: LLM,
        dedup_batch_llm: LLM,
        merge_llm: LLM,
        **kwargs: Any,
    ) -> None:
        self._dedup_single_stage_llm = dedup_single_llm
        self._dedup_batch_stage_llm = dedup_batch_llm
        self._merge_stage_llm = merge_llm
        super().__init__(
            *args,
            llm=StageRoutingLLM(dedup_single_llm, dedup_batch_llm, merge_llm),
            **kwargs,
        )

    def _llm_dedup_decide(
        self,
        candidate: MemoryUnit,
        hits: list[tuple[MemoryUnit, float]],
        *,
        targets: dict[str, MemoryUnit] | None = None,
    ) -> DedupDecision:
        token = _ACTIVE_LLM.set(self._dedup_single_stage_llm)
        try:
            return super()._llm_dedup_decide(candidate, hits, targets=targets)
        finally:
            _ACTIVE_LLM.reset(token)

    def _llm_dedup_decide_batch(
        self,
        items: list[tuple[MemoryUnit, list[tuple[MemoryUnit, float]]]],
        *,
        targets: dict[str, MemoryUnit] | None = None,
    ) -> dict[str, DedupDecision]:
        token = _ACTIVE_LLM.set(self._dedup_batch_stage_llm)
        try:
            return super()._llm_dedup_decide_batch(items, targets=targets)
        finally:
            _ACTIVE_LLM.reset(token)

    def _merge_content(self, old: MemoryUnit, new: MemoryUnit) -> str:
        token = _ACTIVE_LLM.set(self._merge_stage_llm)
        try:
            return super()._merge_content(old, new)
        finally:
            _ACTIVE_LLM.reset(token)


def _is_echo_llm(llm: object) -> bool:
    return type(llm).__name__ == "EchoLLM"


def _is_explicit_echo_spec(spec: object, ctx: Any) -> bool:
    if isinstance(spec, dict):
        return spec.get("target") == "echo"
    if isinstance(spec, str):
        if spec == "echo":
            return True
        llm_ns = ctx.namespaces.get(LlmProducer.TOP_NAME, {})
        raw = llm_ns.get(spec)
        if isinstance(raw, str):
            return raw == "echo"
        if isinstance(raw, dict):
            return raw.get("target") == "echo"
        return getattr(raw, "target", None) == "echo"
    return False


def _resolve_stage_llm(config: Any, param_name: str, stage_instance: str) -> LLM:
    """Resolve an evaluation evolver stage LLM without ever silently falling back to EchoLLM."""
    ctx = config.ctx
    llm_ns = ctx.namespaces.get(LlmProducer.TOP_NAME, {})
    explicit = config.params.get(param_name)
    if explicit is not None:
        llm = LlmProducer.dep(config, param_name)
        explicitly_echo = _is_explicit_echo_spec(explicit, ctx)
    elif config.params.get("llm") is not None:
        shared = config.params.get("llm")
        if shared == "default" and stage_instance in llm_ns:
            llm = LlmProducer.build_named(stage_instance, ctx)
            explicitly_echo = _is_explicit_echo_spec(stage_instance, ctx)
        else:
            llm = LlmProducer.dep(config, "llm")
            explicitly_echo = _is_explicit_echo_spec(shared, ctx)
    elif stage_instance in llm_ns:
        llm = LlmProducer.build_named(stage_instance, ctx)
        explicitly_echo = _is_explicit_echo_spec(stage_instance, ctx)
    else:
        raise ValidationError(
            f"orchestrating_evaluation requires {param_name!r} or 'llm' "
            f"(or llm.{stage_instance}); refusing silent fallback to 'echo'"
        )
    if _is_echo_llm(llm) and not explicitly_echo:
        raise ValidationError(
            f"orchestrating_evaluation resolved {param_name!r} to EchoLLM unexpectedly; "
            f"refusing silent fallback to 'echo'"
        )
    return llm


def _optional_layer_annotator(config: Any) -> Any:
    if "layer_annotator" in config.params:
        name = config.params.get("layer_annotator")
        if not name:
            return None
        return LayerAnnotatorProducer.build_named(str(name), config.ctx)
    namespace = config.ctx.namespaces.get(LayerAnnotatorProducer.TOP_NAME, {})
    if "default" not in namespace:
        return None
    return LayerAnnotatorProducer.build_named("default", config.ctx)


@EvolverProducer.register("orchestrating_evaluation")
def _build(config: Any) -> EvaluationEvolver:
    vector_on = config.get("vector_enabled", True)
    index_builder_default = "hybrid" if vector_on else "fulltext"
    dedup_default = "vector" if vector_on else "keyword"
    extras = {
        key: config.params[key]
        for key in ("dedup_extract", "recent_originals_limit", "related_memories_top_k")
        if key in config.params
    }
    index_builder = IndexBuilderProducer.dep(config, "index_builder", default=index_builder_default)
    dedup_single_llm = _resolve_stage_llm(config, "dedup_single_llm", "dedup")
    dedup_batch_llm = _resolve_stage_llm(config, "dedup_batch_llm", "dedup_batch")
    merge_llm = _resolve_stage_llm(config, "merge_llm", "merge")
    if str((config.get("policies") or {}).get("hierarchy.enabled", "false")).lower() == "true":
        from jiuwen_memory.construction.hierarchy_assembly import optional_hierarchy_composer

        extras["hierarchy_composer"] = optional_hierarchy_composer(
            config,
            index_builder=index_builder,
            llm=merge_llm,
        )
    return EvaluationEvolver(
        extractor=ExtractorProducer.dep(config, default="keyword"),
        abstractor=AbstractorProducer.dep(config, default="concat"),
        associator=AssociatorProducer.dep(config, default="keyword"),
        index_builder=index_builder,
        storage=StoreManagerProducer.resolve(config),
        message_store=_resolve_message_store(config),
        dedup=DedupProducer.dep(config, default=dedup_default),
        dedup_single_llm=dedup_single_llm,
        dedup_batch_llm=dedup_batch_llm,
        merge_llm=merge_llm,
        layer_annotator=_optional_layer_annotator(config),
        router=optional_router(config),
        dedup_medium_similarity=config.get("dedup_medium_similarity", 0.7),
        dedup_high_similarity=config.get("dedup_high_similarity", 0.9),
        **extras,
    )


__all__ = ["EvaluationEvolver", "StageRoutingLLM"]
