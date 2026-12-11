"""Campaign admission and deterministic worker-budget allocation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from mem_eval.storage.run_store import RunStore


@dataclass(frozen=True)
class CampaignPolicy:
    """Global concurrency limits for a multi-run campaign."""

    max_active_runs: int
    total_workers: int


@dataclass(frozen=True)
class CampaignRun:
    """Candidate run competing for shared Gateway and worker capacity."""

    run_id: str
    priority: int
    requested_workers: int
    cache_ready: bool
    cache_hit_estimate: float | None
    cold_cache_authorized: bool
    llm_gateway_url: str
    embedding_gateway_url: str


@dataclass(frozen=True)
class CampaignRejection:
    """Recorded fail-closed rejection reason for a candidate run."""

    run_id: str
    reason: str


@dataclass(frozen=True)
class CampaignPlan:
    """Deterministic admission and per-run worker budget plan."""

    admitted: tuple[CampaignRun, ...]
    rejected: tuple[CampaignRejection, ...]
    per_run_workers: Mapping[str, int]
    total_workers: int
    gateways: Mapping[str, str]


def _validate_inputs(runs: tuple[CampaignRun, ...], policy: CampaignPolicy) -> None:
    if policy.max_active_runs <= 0 or policy.total_workers <= 0:
        raise ValueError("campaign policy limits must be positive")
    if len({item.run_id for item in runs}) != len(runs):
        raise ValueError("campaign run ids must be unique")
    if any(item.requested_workers <= 0 for item in runs):
        raise ValueError("requested workers must be positive")
    invalid_estimate = any(
        item.cache_hit_estimate is not None and not 0.0 <= item.cache_hit_estimate <= 1.0
        for item in runs
    )
    if invalid_estimate:
        raise ValueError("cache hit estimates must be between zero and one")


def _matching_runs(
    runs: tuple[CampaignRun, ...],
    *,
    llm_gateway_url: str,
    embedding_gateway_url: str,
) -> tuple[tuple[CampaignRun, ...], tuple[CampaignRejection, ...]]:
    matching: list[CampaignRun] = []
    rejected: list[CampaignRejection] = []
    for item in runs:
        gateway_differs = (
            item.llm_gateway_url != llm_gateway_url
            or item.embedding_gateway_url != embedding_gateway_url
        )
        if gateway_differs:
            rejected.append(CampaignRejection(item.run_id, "gateway_mismatch"))
        else:
            matching.append(item)
    return tuple(matching), tuple(rejected)


def _filter_cache_candidates(
    matching: tuple[CampaignRun, ...],
) -> tuple[list[CampaignRun], list[CampaignRejection]]:
    candidates: list[CampaignRun] = []
    rejected: list[CampaignRejection] = []
    for item in matching:
        if not item.cache_ready or item.cache_hit_estimate is None:
            rejected.append(CampaignRejection(item.run_id, "cache_coverage_unknown"))
        elif item.cache_hit_estimate <= 0.0 and not item.cold_cache_authorized:
            rejected.append(CampaignRejection(item.run_id, "cold_cache_not_authorized"))
        else:
            candidates.append(item)
    return candidates, rejected


def _allocate_workers(admitted: tuple[CampaignRun, ...], total_workers: int) -> dict[str, int]:
    remaining = {item.run_id: item.requested_workers for item in admitted}
    allocation = {item.run_id: 0 for item in admitted}
    unallocated = total_workers
    while unallocated > 0 and any(remaining.values()):
        progressed = False
        for item in admitted:
            if unallocated == 0:
                break
            if remaining[item.run_id] == 0:
                continue
            allocation[item.run_id] += 1
            remaining[item.run_id] -= 1
            unallocated -= 1
            progressed = True
        if not progressed:
            break
    return allocation


def plan_campaign(
    runs: tuple[CampaignRun, ...],
    policy: CampaignPolicy,
) -> CampaignPlan:
    """Return a fail-closed allocation without starting workers or Gateways."""
    _validate_inputs(runs, policy)
    if not runs:
        return CampaignPlan(
            admitted=(),
            rejected=(),
            per_run_workers=MappingProxyType({}),
            total_workers=0,
            gateways=MappingProxyType({}),
        )

    ordered = tuple(sorted(runs, key=lambda item: (-item.priority, item.run_id)))
    anchor = ordered[0]
    matching, rejected_mismatch = _matching_runs(
        ordered,
        llm_gateway_url=anchor.llm_gateway_url,
        embedding_gateway_url=anchor.embedding_gateway_url,
    )
    order = {item.run_id: index for index, item in enumerate(runs)}

    candidates, rejected_cache = _filter_cache_candidates(matching)
    active_limit = min(policy.max_active_runs, policy.total_workers)
    admitted = tuple(candidates[:active_limit])
    limit_reason = (
        "active_run_limit"
        if policy.max_active_runs <= policy.total_workers
        else "total_worker_limit"
    )
    rejected_active = tuple(
        CampaignRejection(item.run_id, limit_reason) for item in candidates[active_limit:]
    )
    allocation = _allocate_workers(admitted, policy.total_workers)

    return CampaignPlan(
        admitted=admitted,
        rejected=tuple(
            sorted(
                rejected_mismatch + tuple(rejected_cache) + rejected_active,
                key=lambda item: order[item.run_id],
            )
        ),
        per_run_workers=MappingProxyType(allocation),
        total_workers=sum(allocation.values()),
        gateways=MappingProxyType(
            {
                "llm": anchor.llm_gateway_url,
                "embedding": anchor.embedding_gateway_url,
            }
        ),
    )


def apply_campaign_plan(
    plan: CampaignPlan,
    stores: Mapping[str, RunStore],
    *,
    now: datetime | str | None = None,
) -> None:
    """Apply only each run's worker budget; schedule state remains run-local."""
    for run_id, max_workers in plan.per_run_workers.items():
        store = stores.get(run_id)
        if store is None:
            raise KeyError(f"missing RunStore for campaign run: {run_id}")
        schedule = store.get_schedule(run_id)
        if schedule is None:
            raise ValueError(f"run is not configured: {run_id}")
        store.configure_schedule(
            run_id,
            max_workers=max_workers,
            queue_limit=schedule.queue_limit,
            priority=schedule.priority,
            max_attempts=schedule.max_attempts,
            now=now,
        )


__all__ = [
    "CampaignPlan",
    "CampaignPolicy",
    "CampaignRejection",
    "CampaignRun",
    "apply_campaign_plan",
    "plan_campaign",
]
