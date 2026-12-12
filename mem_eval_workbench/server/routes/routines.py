"""Routine plan routes: list, save, and run the weekday daily and Saturday LoCoMo plans."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, status

from mem_eval_workbench.daily.routine_origin import TRIGGER_MANUAL
from mem_eval_workbench.server.routes.deps import get_workbench, remote_user
from mem_eval_workbench.server.schemas.daily import RoutinePlanSaveRequest
from mem_eval_workbench.server.services import daily_trigger_service, routine_plans

router = APIRouter(tags=["routine-plans"])


def _defaults(request: Request) -> dict[str, Any]:
    wb = get_workbench(request)
    return daily_trigger_service.get_trigger_defaults(
        wb.daily_reports, wb.kit_root, task_root=wb.root
    )


@router.get("/api/routine-plans")
def get_routine_plans(request: Request) -> dict[str, Any]:
    """List every routine plan with next/last trigger state and editor metadata."""
    wb = get_workbench(request)
    defaults = _defaults(request)
    return routine_plans.list_routine_plans(
        wb.daily_reports,
        available_targets=defaults["available_targets"],
        recent_sources=defaults["recent_sources"],
    )


@router.post("/api/routine-plans/{plan_id}")
def post_routine_plan(
    request: Request, plan_id: str, body: RoutinePlanSaveRequest
) -> dict[str, Any]:
    """Save one routine plan's configuration."""
    wb = get_workbench(request)
    return routine_plans.save_routine_plan(
        wb.daily_reports,
        plan_id,
        body.model_dump(exclude_unset=True),
        available_targets=_defaults(request)["available_targets"],
    )


@router.post("/api/routine-plans/{plan_id}/run", status_code=status.HTTP_202_ACCEPTED)
def post_routine_plan_run(request: Request, plan_id: str) -> dict[str, Any]:
    """Start one routine plan now with its saved configuration (recorded as a manual run)."""
    wb = get_workbench(request)
    payload = routine_plans.manual_run_payload(
        wb.daily_reports, plan_id, available_targets=_defaults(request)["available_targets"]
    )
    return daily_trigger_service.start_daily_run(
        wb.daily_reports,
        payload,
        daily_trigger_service.DailyRunLaunchContext(
            bench=wb.bench,
            kit=wb.kit_root,
            sut=wb.sut,
            triggered_by=remote_user(request) or "console",
            routine_plan=plan_id,
            trigger=TRIGGER_MANUAL,
            credential=wb.credential,
        ),
    )
