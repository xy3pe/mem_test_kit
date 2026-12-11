"""Targeted evaluation sets and sampling preset routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, status

from mem_eval_workbench.server.routes.deps import get_workbench
from mem_eval_workbench.server.schemas.eval_sets import (
    EvalSetCreateRequest,
    EvalSetPreviewRequest,
)
from mem_eval_workbench.server.services import sampling_service

router = APIRouter(tags=["eval_sets"])


@router.get("/api/sampling/presets")
def get_sampling_presets(request: Request) -> dict[str, Any]:
    """List available sampling presets and question counts."""
    wb = get_workbench(request)
    return {"presets": sampling_service.catalog(wb.kit_root)}


@router.get("/api/eval-sets/questions")
def get_eval_set_questions(request: Request) -> dict[str, Any]:
    """Return available question catalog for targeted re-evaluation."""
    wb = get_workbench(request)
    return sampling_service.targeted_question_catalog(wb.kit_root, bench=wb.bench)


@router.post("/api/eval-sets/preview")
def post_eval_set_preview(request: Request, body: EvalSetPreviewRequest) -> dict[str, Any]:
    """Preview matched/missing query IDs and unique history count."""
    wb = get_workbench(request)
    return sampling_service.preview_targeted_queries(wb.kit_root, body.query_ids, bench=wb.bench)


@router.post("/api/eval-sets", status_code=status.HTTP_201_CREATED)
def post_eval_set(request: Request, body: EvalSetCreateRequest) -> dict[str, Any]:
    """Create and persist a reusable targeted evaluation set."""
    wb = get_workbench(request)
    return sampling_service.save_eval_set(
        wb.root,
        body.query_ids,
        label=body.label,
        source_run=body.source_run,
    )


@router.get("/api/eval-sets/{eval_set_id}")
def get_eval_set(request: Request, eval_set_id: str) -> dict[str, Any]:
    """Fetch a persisted targeted evaluation set by ID."""
    wb = get_workbench(request)
    return sampling_service.get_eval_set(wb.root, eval_set_id)
