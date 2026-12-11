"""Operational routes: SUT schema, retention prune, alert policy, cache & environments."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request, Response

from mem_eval_workbench.server.middleware import bytes_etag
from mem_eval_workbench.server.routes.deps import etag_response, get_workbench
from mem_eval_workbench.server.schemas.ops import (
    AlertPolicyRequest,
    CacheDefaultsUpdateRequest,
    MaintenancePruneRequest,
)
from mem_eval_workbench.server.services import (
    canvas_service,
    environment_service,
    ops_service,
    task_store,
)

router = APIRouter(tags=["ops"])


@router.get("/api/sut-schema")
def get_sut_schema(request: Request) -> Response:
    """Return declarative static SUT parameter schema with ETag caching."""
    wb = get_workbench(request)
    payload = canvas_service.load_sut_schema(wb.sut)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return etag_response(request, raw, "application/json; charset=utf-8", etag=bytes_etag(raw))


@router.post("/api/maintenance/prune")
def post_maintenance_prune(request: Request, body: MaintenancePruneRequest) -> dict[str, Any]:
    """Dry-run or execute daily retention cleanup."""
    wb = get_workbench(request)
    prune_fn = getattr(request.app.state, "prune_fn", None)
    return ops_service.run_maintenance_prune(
        wb.daily_reports,
        prune_fn=prune_fn,
        keep_days=body.keep_days,
        apply=body.apply,
        skip_backend=body.skip_backend,
    )


@router.get("/api/alerts/policy")
def get_alerts_policy(request: Request) -> dict[str, Any]:
    """Read current regression gate webhook alert policy."""
    wb = get_workbench(request)
    return ops_service.get_alert_policy(wb.root)


@router.post("/api/alerts/policy")
def post_alerts_policy(request: Request, body: AlertPolicyRequest) -> dict[str, Any]:
    """Validate and persist regression gate webhook alert policy."""
    wb = get_workbench(request)
    return ops_service.save_alert_policy(wb.root, body.model_dump())


@router.get("/api/cache-defaults")
@router.get("/api/cache/defaults", include_in_schema=False)
def get_cache_defaults(request: Request) -> dict[str, bool]:
    """Read default LLM & embedding cache switches for new tasks."""
    wb = get_workbench(request)
    return task_store.cache_defaults(wb.root)


@router.post("/api/cache-defaults")
@router.post("/api/cache/defaults", include_in_schema=False)
def post_cache_defaults(request: Request, body: CacheDefaultsUpdateRequest) -> dict[str, bool]:
    """Update default LLM & embedding cache switches."""
    wb = get_workbench(request)
    raw = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    return task_store.update_cache_default(wb.root, raw)


@router.get("/api/cache-usage")
@router.get("/api/ops/cache-usage", include_in_schema=False)
def get_cache_usage(request: Request) -> dict[str, Any]:
    """Measure shared and isolated task SQLite cache disk usage."""
    wb = get_workbench(request)
    return task_store.cache_usage(wb.root, wb.bench)


@router.get("/api/ops/environments")
def get_ops_environments(request: Request) -> dict[str, Any]:
    """Return execution environment, virtualenv, and backend image inventory."""
    wb = get_workbench(request)
    return environment_service.inventory(wb.bench, kit_root=wb.kit_root)
