"""Liveness (/healthz) and readiness (/readyz) probe endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from mem_eval_workbench.server.routes.deps import get_workbench
from mem_eval_workbench.server.schemas.common import HealthResponse
from mem_eval_workbench.server.services.ops_service import check_disk_readiness

router = APIRouter(tags=["health"])


@router.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    """Lightweight liveness probe."""
    return HealthResponse(status="ok")


@router.get("/readyz")
def readyz(request: Request) -> JSONResponse:
    """Readiness probe verifying root/reports directories and disk watermark."""
    wb = get_workbench(request)
    root_ok = wb.root.is_dir()
    reports_parent_ok = wb.daily_reports.is_dir() or wb.daily_reports.parent.is_dir()
    disk = check_disk_readiness(wb.root, min_free_gb=wb.config.disk_min_free_gb)
    disk_ok = bool(disk.get("ok", True))
    ready = root_ok and reports_parent_ok and disk_ok
    payload = {
        "status": "ready" if ready else "degraded",
        "checks": {
            "root_dir": {"ok": root_ok, "path": str(wb.root)},
            "daily_reports_dir": {"ok": reports_parent_ok, "path": str(wb.daily_reports)},
            "disk": disk,
        },
    }
    return JSONResponse(status_code=200 if ready else 503, content=payload)
