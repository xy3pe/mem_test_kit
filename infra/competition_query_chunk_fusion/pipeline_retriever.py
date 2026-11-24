# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Competition retriever with bounded multi-chunk recall and fusion."""

from __future__ import annotations

import logging
import inspect
from dataclasses import replace
from threading import BoundedSemaphore
from time import perf_counter
from uuid import uuid4

from jiuwen_memory.common.errors import BackendError, ValidationError, safe_error_message
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger, redact_for_log
from jiuwen_memory.common.reranker.base import Reranker, RerankerProducer
from jiuwen_memory.common.type_def import (
    ChannelError,
    RecallBatch,
    RecallResult,
    RetrievalPipeline,
    Scope,
    ScoredCandidate,
    ScoredMemoryUnit,
    ScoredUnit,
    and_merge,
    is_retrieval_candidate,
)
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.discloser import Discloser, DiscloserProducer
from jiuwen_memory.retrieval.fuser import Fuser, FuserProducer
from jiuwen_memory.retrieval.query_parser import QueryParser, QueryParserProducer
from jiuwen_memory.retrieval.query_parser_impl.query_chunker import QUERY_CHUNK_MAX_CHARS
from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import ParsedQueryBatch
from jiuwen_memory.retrieval.retriever import Retriever, RetrieverProducer
from jiuwen_memory.retrieval.schema_temporal.pipeline import (
    SchemaTemporalPipelineExtension,
    build_schema_temporal_extension,
)
from jiuwen_memory.retrieval.types import (
    DisclosureLevel,
    ParsedQuery,
    RecallChannel,
    RetrievalQuery,
    RetrievalResult,
    TrajectoryStep,
)
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name

from .predicate_builder import build_system_filters
from .unit_reader import UnitReader

logger = get_logger(__name__)

_MAX_CONCURRENT_QUERY_BRANCHES = 16
_QUERY_BRANCH_SEMAPHORE = BoundedSemaphore(_MAX_CONCURRENT_QUERY_BRANCHES)
_MAX_EVIDENCE_PER_CANDIDATE = 64
_RECHECK_TAKES_QUERY = "query" in inspect.signature(is_retrieval_candidate).parameters


class PipelineRetriever(Retriever):
    """Run each query chunk through recall, then fuse and rerank once globally."""

    def __init__(
        self,
        parser: QueryParser,
        fuser: Fuser,
        discloser: Discloser,
        unit_reader: UnitReader | None,
        reranker: Reranker | None = None,
        over_fetch_factor: int = 4,
        over_fetch_floor: int = 60,
        recall_max: int = 100,
        rerank_max: int = 60,
        min_score: float = 0.0,
        min_score_ratio: float = 0.0,
        min_score_ratio_uncalibrated: float = 0.0,
        min_results: int = 0,
        *,
        domain_store: DomainStore,
        schema_temporal_extension: SchemaTemporalPipelineExtension | None = None,
    ) -> None:
        self._parser = parser
        self._fuser = fuser
        self._discloser = discloser
        self._reader = unit_reader
        self._domain = domain_store
        self._schema_temporal_extension = schema_temporal_extension
        self._reranker = reranker
        self._over_fetch_factor = max(1, int(over_fetch_factor))
        self._over_fetch_floor = max(1, int(over_fetch_floor))
        self._recall_max = max(0, int(recall_max))
        if 0 < self._recall_max < self._over_fetch_floor:
            logger.warning(
                "recall_max(%d) < over_fetch_floor(%d): recall_max wins",
                self._recall_max,
                self._over_fetch_floor,
            )
        self._rerank_max = max(1, int(rerank_max))
        self._min_score = float(min_score)
        self._min_score_ratio = float(min_score_ratio)
        self._min_score_ratio_uncalibrated = float(min_score_ratio_uncalibrated)
        self._min_results = max(0, int(min_results))

    @property
    def storage(self) -> DomainStore:
        return self._domain

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.RETRIEVER

    def health(self) -> None:
        return None

    def retrieve(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        if query.top_k <= 0:
            raise ValidationError(f"top_k must be positive, got {query.top_k}")
        if query.max_tokens is not None and query.max_tokens <= 0:
            raise ValidationError(f"max_tokens must be positive, got {query.max_tokens}")
        if query.channels == []:
            raise ValidationError("channels must be omitted or contain at least one channel")

        started_at = perf_counter()
        trace_id = uuid4().hex[:16]
        scope_dims = _scope_log_dims(scope)
        traj: list[TrajectoryStep] = []
        trace = query.with_trajectory

        def record_step(
            stage: str,
            cost_ms: float,
            n: int = 0,
            channel: RecallChannel | None = None,
            detail: dict[str, str] | None = None,
        ) -> None:
            if trace:
                traj.append(
                    TrajectoryStep(
                        stage=stage,
                        channel=channel,
                        candidate_count=n,
                        cost_ms=cost_ms,
                        detail=detail or {},
                    )
                )

        def step(stage: str, t0: float, n: int = 0, channel=None, detail=None) -> None:
            record_step(stage, (perf_counter() - t0) * 1000.0, n, channel, detail)

        if not query.text.strip():
            step("parse", perf_counter(), detail={"skipped": "empty_query"})
            return RetrievalResult(items=[], trajectory=traj)

        t0 = perf_counter()
        batch = self._parse_chunks(query)
        parsed_chunks = list(batch.queries)
        if not parsed_chunks:
            step("parse", t0, detail={"skipped": "empty_after_parse"})
            return RetrievalResult(items=[], trajectory=traj)

        user_filters = parsed_chunks[0].scalar_filters
        enabled_channels = self._prepare_chunks(query, parsed_chunks)
        parse_detail = {
            "chunks": str(len(parsed_chunks)),
            "original_chunks": str(batch.plan.original_chunk_count),
            "truncated": str(batch.plan.truncated),
            "dropped_chunks": str(batch.plan.dropped_chunks),
            "rewrite_skipped": str(batch.rewrite_skipped),
            "embedding_fallback": str(batch.embedding_fallback),
        }
        step("parse", t0, n=sum(len(parsed.tokens) for parsed in parsed_chunks), detail=parse_detail)
        if batch.plan.truncated:
            logger.warning(
                "Retriever query chunks truncated: trace_id=%s scope_dims=%s "
                "kept=%d dropped=%d original=%d",
                trace_id,
                scope_dims,
                len(parsed_chunks),
                batch.plan.dropped_chunks,
                batch.plan.original_chunk_count,
            )

        recall_k = max(query.top_k * self._over_fetch_factor, self._over_fetch_floor)
        if self._recall_max > 0:
            recall_k = min(recall_k, self._recall_max)
        budget_n = max(self._rerank_max, query.top_k)

        pipeline = self._domain.preferred_retrieval_pipeline()
        t0 = perf_counter()
        errors: list[ChannelError] = []
        fused = self._recall_and_fuse(
            scope,
            pipeline,
            parsed_chunks,
            enabled_channels,
            recall_k,
            budget_n,
            errors,
        )
        recall_ms = (perf_counter() - t0) * 1000.0
        errors = _aggregate_errors(errors)
        for error in errors:
            logger.warning(
                "Retriever.recall degraded: trace_id=%s scope_dims=%s channel=%s "
                "source=%s error_type=%s error=%s",
                trace_id,
                scope_dims,
                error.channel.value,
                error.source,
                error.error_type,
                redact_for_log(error.message),
            )
        record_step(
            "recall",
            recall_ms,
            len(fused),
            detail={
                "pipeline": pipeline.value,
                "chunks": str(len(parsed_chunks)),
                "truncated": str(batch.plan.truncated),
                "errors": str(len(errors)),
                "embedding_fallback": str(batch.embedding_fallback),
            },
        )

        explain_fusion = getattr(self._fuser, "explain", None)
        fusion_detail = explain_fusion() if callable(explain_fusion) else {}
        record_step("fuse", 0.0, n=len(fused), detail=fusion_detail)

        survivors = list(fused[:budget_n])
        units = {candidate.unit_id: candidate.unit for candidate in survivors}
        record_step("recheck", 0.0, n=len(survivors), detail={"dropped": "0"})

        primary = parsed_chunks[0]
        do_rerank = query.rerank if query.rerank is not None else (self._reranker is not None)
        reranked = False
        calibrated = False
        if do_rerank and self._reranker is not None and survivors:
            t0 = perf_counter()
            scores, rerank_detail = self._rerank_chunks(parsed_chunks, survivors, units)
            if scores is None:
                step("rerank", t0, n=len(survivors), detail=rerank_detail)
            else:
                order = sorted(range(len(survivors)), key=lambda index: scores[index], reverse=True)
                survivors = [replace(survivors[index], score=scores[index]) for index in order]
                reranked = True
                calibrated = len(parsed_chunks) == 1
                step("rerank", t0, n=len(survivors), detail=rerank_detail)
        elif do_rerank and self._reranker is None:
            record_step(
                "rerank", 0.0, n=len(survivors), detail={"skipped": "no_reranker_configured"}
            )

        t0 = perf_counter()
        survivors, threshold_detail = apply_threshold(
            survivors,
            query.top_k,
            calibrated=calibrated,
            min_score=self._min_score,
            min_score_ratio=self._min_score_ratio,
            min_score_ratio_uncalibrated=self._min_score_ratio_uncalibrated,
            min_results=self._min_results,
        )
        step("threshold", t0, n=len(survivors), detail=threshold_detail)

        final = survivors[: query.top_k]
        t0 = perf_counter()
        items = self._discloser.disclose(
            primary, final, units, query.disclosure, max_tokens=query.max_tokens
        )
        disclose_detail = {}
        if query.disclosure == DisclosureLevel.ADAPTIVE:
            disclose_detail = {
                "mode": "adaptive",
                "max_tokens": str(query.max_tokens or ""),
                "estimated_tokens": str(sum(_estimate_tokens(item.content) for item in items)),
                "levels": ",".join(item.level.value for item in items),
            }
        step("disclose", t0, n=len(items), detail=disclose_detail)

        logger.debug(
            "Retriever.retrieve done: trace_id=%s scope_dims=%s chunks=%d fused=%d "
            "survivors=%d returned=%d reranked=%s cost_ms=%.2f",
            trace_id,
            scope_dims,
            len(parsed_chunks),
            len(fused),
            len(survivors),
            len(items),
            reranked,
            (perf_counter() - started_at) * 1000.0,
        )
        result = RetrievalResult(items=items, trajectory=traj, errors=errors)
        if self._schema_temporal_extension is None:
            return result
        return self._schema_temporal_extension.apply(
            scope,
            query,
            primary,
            list(final),
            units,
            result,
            user_filters=user_filters,
            record_step=step,
        )

    def _parse_chunks(self, query: RetrievalQuery) -> ParsedQueryBatch:
        return self._parser.parse_chunks(query)

    def _prepare_chunks(
        self, query: RetrievalQuery, parsed_chunks: list[ParsedQuery]
    ) -> list[list[RecallChannel] | None]:
        enabled_channels: list[list[RecallChannel] | None] = []
        for parsed in parsed_chunks:
            sys_filters = build_system_filters(
                parsed.as_of, parsed.time_from, parsed.time_to, query.include_archived
            )
            user_filters = parsed.scalar_filters
            parsed.scalar_filters = and_merge(user_filters, sys_filters)
            parsed.include_archived = query.include_archived
            parsed.recheck_filters = user_filters
            parsed.extensions = dict(query.extensions)
            enabled_channels.append(
                query.channels if query.channels is not None else (parsed.channels or None)
            )
        return enabled_channels

    def _recall_and_fuse(
        self,
        scope: Scope,
        pipeline: RetrievalPipeline,
        parsed_chunks: list[ParsedQuery],
        enabled_channels: list[list[RecallChannel] | None],
        recall_k: int,
        budget_n: int,
        errors: list[ChannelError],
    ) -> list[ScoredMemoryUnit]:
        if pipeline == RetrievalPipeline.RECALL_GET_RANK:
            return self._recall_get_rank(
                scope, parsed_chunks, enabled_channels, recall_k, errors
            )
        if pipeline == RetrievalPipeline.RECALL_AND_GET_RANK:
            return self._recall_and_get_rank(
                scope, parsed_chunks, enabled_channels, recall_k, errors
            )
        return self._retrieve_ranked(
            scope, parsed_chunks, enabled_channels, recall_k, budget_n, errors
        )

    def _recall_get_rank(
        self,
        scope: Scope,
        parsed_chunks: list[ParsedQuery],
        enabled_channels: list[list[RecallChannel] | None],
        recall_k: int,
        errors: list[ChannelError],
    ) -> list[ScoredMemoryUnit]:
        recalled_by_chunk: list[tuple[ParsedQuery, RecallResult[ScoredUnit]]] = []
        unit_ids: list[str] = []
        seen_ids: set[str] = set()
        for parsed, channels in zip(parsed_chunks, enabled_channels):
            recalled = self._chunk_call(
                lambda parsed=parsed, channels=channels: self._domain.recall(
                    scope, parsed, channels=channels, recall_limit=recall_k
                ),
                channels,
                errors,
            )
            if recalled is None:
                continue
            recalled_by_chunk.append((parsed, recalled))
            errors.extend(recalled.errors)
            for batch in recalled.batches:
                for candidate in batch.candidates:
                    if candidate.unit_id not in seen_ids:
                        seen_ids.add(candidate.unit_id)
                        unit_ids.append(candidate.unit_id)

        if not unit_ids:
            return []
        try:
            with _QUERY_BRANCH_SEMAPHORE:
                loaded_units = self._domain.get(scope, unit_ids)
        except BackendError as exc:
            errors.append(
                ChannelError(
                    RecallChannel.KEYWORD,
                    "chunk_point_read",
                    type(exc).__name__,
                    safe_error_message(exc),
                )
            )
            return []
        units = {unit.id: unit for unit in loaded_units}

        fused: list[ScoredMemoryUnit] = []
        score_by_id: dict[str, float] = {}
        representative: dict[str, ScoredMemoryUnit] = {}
        evidence_by_id: dict[str, list] = {}
        for parsed, recalled in recalled_by_chunk:
            materialized = _materialize_recalled_from_units(recalled, units, parsed)
            errors.extend(materialized.errors)
            chunk_fused = self._fuser.fuse(
                parsed, [batch.candidates for batch in materialized.batches]
            )
            _accumulate_fused(
                chunk_fused, score_by_id, representative, evidence_by_id
            )
        for unit_id, score in score_by_id.items():
            fused.append(
                replace(
                    representative[unit_id],
                    score=score,
                    evidence=evidence_by_id[unit_id][:_MAX_EVIDENCE_PER_CANDIDATE],
                )
            )
        fused.sort(key=lambda candidate: candidate.score, reverse=True)
        return fused

    def _recall_and_get_rank(
        self,
        scope: Scope,
        parsed_chunks: list[ParsedQuery],
        enabled_channels: list[list[RecallChannel] | None],
        recall_k: int,
        errors: list[ChannelError],
    ) -> list[ScoredMemoryUnit]:
        fused: list[ScoredMemoryUnit] = []
        score_by_id: dict[str, float] = {}
        representative: dict[str, ScoredMemoryUnit] = {}
        evidence_by_id: dict[str, list] = {}
        for parsed, channels in zip(parsed_chunks, enabled_channels):
            materialized = self._chunk_call(
                lambda parsed=parsed, channels=channels: self._domain.recall_and_get(
                    scope, parsed, channels=channels, recall_limit=recall_k
                ),
                channels,
                errors,
            )
            if materialized is None:
                continue
            errors.extend(materialized.errors)
            filtered = _filter_materialized(materialized, parsed)
            chunk_fused = self._fuser.fuse(
                parsed, [batch.candidates for batch in filtered.batches]
            )
            _accumulate_fused(
                chunk_fused, score_by_id, representative, evidence_by_id
            )
        for unit_id, score in score_by_id.items():
            fused.append(
                replace(
                    representative[unit_id],
                    score=score,
                    evidence=evidence_by_id[unit_id][:_MAX_EVIDENCE_PER_CANDIDATE],
                )
            )
        fused.sort(key=lambda candidate: candidate.score, reverse=True)
        return fused

    def _retrieve_ranked(
        self,
        scope: Scope,
        parsed_chunks: list[ParsedQuery],
        enabled_channels: list[list[RecallChannel] | None],
        recall_k: int,
        budget_n: int,
        errors: list[ChannelError],
    ) -> list[ScoredMemoryUnit]:
        fused: list[ScoredMemoryUnit] = []
        score_by_id: dict[str, float] = {}
        representative: dict[str, ScoredMemoryUnit] = {}
        evidence_by_id: dict[str, list] = {}
        for parsed, channels in zip(parsed_chunks, enabled_channels):
            ranked = self._chunk_call(
                lambda parsed=parsed, channels=channels: self._domain.retrieve(
                    scope,
                    parsed,
                    self._fuser,
                    channels=channels,
                    recall_limit=recall_k,
                    rank_limit=budget_n,
                ),
                channels,
                errors,
            )
            if ranked is None:
                continue
            errors.extend(ranked.errors)
            _accumulate_fused(
                ranked.candidates, score_by_id, representative, evidence_by_id
            )
        for unit_id, score in score_by_id.items():
            fused.append(
                replace(
                    representative[unit_id],
                    score=score,
                    evidence=evidence_by_id[unit_id][:_MAX_EVIDENCE_PER_CANDIDATE],
                )
            )
        fused.sort(key=lambda candidate: candidate.score, reverse=True)
        return fused

    @staticmethod
    def _chunk_call(call, channels: list[RecallChannel] | None, errors: list[ChannelError]):
        try:
            with _QUERY_BRANCH_SEMAPHORE:
                return call()
        except BackendError as exc:
            channel = channels[0] if channels else RecallChannel.KEYWORD
            errors.append(
                ChannelError(
                    channel,
                    "chunk_recall",
                    type(exc).__name__,
                    safe_error_message(exc),
                )
            )
            return None

    def _rerank_chunks(
        self,
        parsed_chunks: list[ParsedQuery],
        survivors: list[ScoredMemoryUnit],
        units,
    ) -> tuple[list[float] | None, dict[str, str]]:
        candidate_texts = [units[candidate.unit_id].content for candidate in survivors]
        if len(parsed_chunks) == 1:
            single = parsed_chunks[0]
            raw = single.raw or ""
            query_text = raw if len(raw) <= QUERY_CHUNK_MAX_CHARS else single.rewritten
            try:
                scores = self._reranker.rerank(
                    query_text or single.rewritten or raw,
                    candidate_texts,
                )
            except BackendError as exc:
                return None, {
                    "degraded": type(exc).__name__,
                    "error": redact_for_log(str(exc)),
                }
            if len(scores) != len(survivors):
                return None, {
                    "degraded": "InvalidRerankResult",
                    "expected": str(len(survivors)),
                    "actual": str(len(scores)),
                }
            return list(scores), {}

        totals = [0.0] * len(survivors)
        for parsed in parsed_chunks:
            try:
                scores = self._reranker.rerank(
                    parsed.rewritten or parsed.raw,
                    candidate_texts,
                )
            except BackendError as exc:
                return None, {
                    "degraded": type(exc).__name__,
                    "error": redact_for_log(str(exc)),
                }
            if len(scores) != len(survivors):
                return None, {
                    "degraded": "InvalidRerankResult",
                    "expected": str(len(survivors)),
                    "actual": str(len(scores)),
                }
            for index, score in enumerate(scores):
                totals[index] += float(score)
        return [score / len(parsed_chunks) for score in totals], {
            "mode": "chunk_mean",
            "chunks": str(len(parsed_chunks)),
        }


def _accumulate_fused(
    candidates: list[ScoredCandidate],
    scores: dict[str, float],
    representatives: dict[str, ScoredMemoryUnit],
    evidence_by_id: dict[str, list],
) -> None:
    for candidate in candidates:
        if not isinstance(candidate, ScoredMemoryUnit):
            raise TypeError("multi-chunk fusion requires materialized candidates")
        unit_id = candidate.unit_id
        scores[unit_id] = scores.get(unit_id, 0.0) + float(candidate.score)
        if unit_id not in representatives:
            representatives[unit_id] = candidate
            evidence_by_id[unit_id] = []
        evidence_by_id[unit_id].extend(candidate.evidence)


# -- Registration -------------------------------------------------------------------------


@RetrieverProducer.register("pipeline")
def _build(config):
    manager = StoreManagerProducer.resolve(config)
    kv_name = resolve_name(config, "kv_store")
    kv = manager.kv(kv_name) if manager.has_kv(kv_name) else None
    domain = manager.domain_store(resolve_name(config, "domain_store"))
    reranker = (
        RerankerProducer.dep(config, default="overlap")
        if config.get("rerank_enabled", True)
        else None
    )
    discloser = DiscloserProducer.dep(config, default="truncating")
    return PipelineRetriever(
        QueryParserProducer.dep(config, default="simple"),
        FuserProducer.dep(config, default="rrf"),
        discloser,
        UnitReader(kv) if kv is not None else None,
        reranker,
        over_fetch_factor=int(Factory.cfg_get(config, "over_fetch_factor", 4)),
        over_fetch_floor=int(Factory.cfg_get(config, "over_fetch_floor", 60)),
        recall_max=int(Factory.cfg_get(config, "recall_max", 100)),
        rerank_max=int(Factory.cfg_get(config, "rerank_max", 60)),
        min_score=float(Factory.cfg_get(config, "min_score", 0.0)),
        min_score_ratio=float(Factory.cfg_get(config, "min_score_ratio", 0.0)),
        min_score_ratio_uncalibrated=float(
            Factory.cfg_get(config, "min_score_ratio_uncalibrated", 0.0)
        ),
        min_results=int(Factory.cfg_get(config, "min_results", 0)),
        domain_store=domain,
        schema_temporal_extension=build_schema_temporal_extension(
            config,
            manager,
            domain,
            reranker,
            discloser,
        ),
    )


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def apply_threshold(
    survivors: list[ScoredCandidate],
    top_k: int,
    *,
    calibrated: bool,
    min_score: float = 0.0,
    min_score_ratio: float = 0.0,
    min_score_ratio_uncalibrated: float = 0.0,
    min_results: int = 0,
) -> tuple[list[ScoredCandidate], dict[str, str]]:
    n_in = len(survivors)
    positive = sorted(
        (candidate for candidate in survivors if candidate.score > 0.0),
        key=lambda candidate: candidate.score,
        reverse=True,
    )
    abs_min = min_score if calibrated else 0.0
    ratio = min_score_ratio if calibrated else min_score_ratio_uncalibrated
    base_detail = {
        "in": str(n_in),
        "positive": str(len(positive)),
        "calibrated": str(calibrated),
        "min_score": f"{abs_min:g}",
        "min_score_ratio": f"{ratio:g}",
    }
    if not positive:
        return [], {
            **base_detail,
            "passed": "0",
            "backfilled": "0",
            "out": "0",
            "dropped": str(n_in),
        }

    max_score = positive[0].score

    def _pass(score: float) -> bool:
        if abs_min > 0.0 and score < abs_min:
            return False
        if ratio > 0.0 and max_score > 0.0 and score < ratio * max_score:
            return False
        return True

    n_pass = 0
    for candidate in positive:
        if _pass(candidate.score):
            n_pass += 1
        else:
            break

    floor = min(max(0, int(min_results)), top_k) if min_results > 0 else 0
    keep_n = max(n_pass, floor)
    kept = positive[:keep_n]
    backfilled = max(0, len(kept) - n_pass)
    return kept, {
        **base_detail,
        "passed": str(n_pass),
        "backfilled": str(backfilled),
        "out": str(len(kept)),
        "dropped": str(n_in - len(kept)),
    }


def _format_channels(channels: list[RecallChannel] | None, *, auto_label: str) -> str:
    if channels is None:
        return auto_label
    if not channels:
        return "all"
    return ",".join(channel.value for channel in channels)


def _scope_log_dims(scope: Scope) -> str:
    dims: list[str] = []
    if scope.org:
        dims.append("org")
    if scope.space:
        dims.append("space")
    if scope.user:
        dims.append("user")
    if scope.agent:
        dims.append("agent")
    if scope.session:
        dims.append("session")
    return ",".join(dims) if dims else "none"


def _materialize_recalled_from_units(
    recalled: RecallResult[ScoredUnit],
    units,
    query: ParsedQuery,
) -> RecallResult[ScoredMemoryUnit]:
    batches: list[RecallBatch[ScoredMemoryUnit]] = []
    errors = list(recalled.errors)
    for batch in recalled.batches:
        materialized: list[ScoredMemoryUnit] = []
        for candidate in batch.candidates:
            unit = units.get(candidate.unit_id)
            if unit is None:
                errors.append(
                    ChannelError(
                        batch.channel,
                        batch.source,
                        "MissingMemoryUnit",
                        f"MemoryUnit not found: {candidate.unit_id}",
                    )
                )
                continue
            scored = ScoredMemoryUnit(
                unit, candidate.score, candidate.channel, candidate.evidence
            )
            if _passes_recheck(scored, query):
                materialized.append(scored)
        batches.append(RecallBatch(batch.channel, batch.source, materialized))
    return RecallResult(batches=batches, errors=errors)


def _filter_materialized(
    result: RecallResult[ScoredMemoryUnit], query: ParsedQuery
) -> RecallResult[ScoredMemoryUnit]:
    batches: list[RecallBatch[ScoredMemoryUnit]] = []
    for batch in result.batches:
        candidates = [
            candidate
            for candidate in batch.candidates
            if _passes_recheck(candidate, query)
        ]
        batches.append(RecallBatch(batch.channel, batch.source, candidates))
    return RecallResult(batches=batches, errors=result.errors)


def _passes_recheck(candidate: ScoredMemoryUnit, query: ParsedQuery) -> bool:
    if _RECHECK_TAKES_QUERY:
        return is_retrieval_candidate(
            candidate.unit,
            query,
            filters=query.recheck_filters,
        )
    return is_retrieval_candidate(
        candidate.unit,
        as_of=query.as_of,
        time_from=query.time_from,
        time_to=query.time_to,
        filters=query.recheck_filters,
        include_archived=query.include_archived,
    )


def _aggregate_errors(errors: list[ChannelError]) -> list[ChannelError]:
    grouped: dict[tuple[RecallChannel, str, str], tuple[int, ChannelError]] = {}
    for error in errors:
        key = (error.channel, error.source, error.error_type)
        count, first = grouped.get(key, (0, error))
        grouped[key] = (count + 1, first)
    aggregated: list[ChannelError] = []
    for count, error in grouped.values():
        message = error.message if count == 1 else f"{error.message} (count={count})"
        aggregated.append(
            ChannelError(error.channel, error.source, error.error_type, message)
        )
    return aggregated
