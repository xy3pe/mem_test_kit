"""Storage & Memory Explorer routes (/api/explorer/*)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse

from mem_eval_workbench.server.routes.deps import get_workbench, json_payload_response
from mem_eval_workbench.server.services import explorer_service

router = APIRouter(tags=["explorer"])


@router.get("/api/explorer")
def get_explorer_catalog(request: Request) -> dict[str, Any]:
    """List tasks visible in the Memory Explorer and whether MCP mode is enabled."""
    wb = get_workbench(request)
    return {
        "tasks": explorer_service.task_catalog(wb.root, daily_reports=wb.daily_reports),
        "mcp": bool(wb.explorer_mcp),
    }


@router.get("/api/explorer/resolve-report")
def get_explorer_resolve_report(
    request: Request,
    date: str = Query(default=""),
    run: str = Query(default=""),
) -> dict[str, Any]:
    """Resolve a console task ID for a daily report directory."""
    wb = get_workbench(request)
    tid = explorer_service.resolve_report_task(
        wb.root, date=date.strip(), run_name=run.strip(), daily_reports=wb.daily_reports
    )
    return {"task_id": tid}


@router.get("/api/explorer/mcp/logs")
def get_explorer_mcp_logs(request: Request) -> Response:
    """Proxy log pagination to a configured local MCP Explorer."""
    wb = get_workbench(request)
    code, payload = explorer_service.mcp_read(
        wb.explorer_mcp,
        "logs",
        None,
        dict(request.query_params),
        request.headers.get("Authorization"),
    )
    return json_payload_response(payload, status_code=code)


@router.post("/api/explorer/mcp/{operation}")
def post_explorer_mcp_read(
    request: Request,
    operation: str,
    body: dict[str, Any],
) -> Response:
    """Proxy a read-only Explorer query to a configured local MCP Explorer."""
    wb = get_workbench(request)
    code, payload = explorer_service.mcp_read(
        wb.explorer_mcp,
        operation,
        body,
        dict(request.query_params),
        request.headers.get("Authorization"),
    )
    return json_payload_response(payload, status_code=code)


@router.get("/api/explorer/{task_id}/stores/{store_id}/export.json")
def get_explorer_sample_export(
    request: Request,
    task_id: str,
    store_id: str,
    include_observer: bool = Query(default=False),
) -> StreamingResponse:
    """Stream a single-file JSON export for one history store in ``task_id``."""
    wb = get_workbench(request)
    filename, stream = explorer_service.export_task_stream(
        wb.root,
        wb.daily_reports,
        task_id,
        store_id=store_id,
        include_observer=include_observer,
    )
    return StreamingResponse(
        stream,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/api/explorer/{task_id}/export.json")
def get_explorer_task_export(
    request: Request,
    task_id: str,
    include_observer: bool = Query(default=False),
) -> StreamingResponse:
    """Stream a single-file JSON export for all samples and questions in ``task_id``."""
    wb = get_workbench(request)
    filename, stream = explorer_service.export_task_stream(
        wb.root,
        wb.daily_reports,
        task_id,
        include_observer=include_observer,
    )
    return StreamingResponse(
        stream,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/api/explorer/{task_id}/stores")
def get_explorer_stores(
    request: Request,
    task_id: str,
    history: str | None = Query(default=None),
) -> dict[str, Any]:
    """List history build stores available for ``task_id``."""
    wb = get_workbench(request)
    folder = explorer_service.resolve_task_folder(wb.root, wb.daily_reports, task_id)
    return explorer_service.store_catalog(folder, history=history)


@router.get("/api/explorer/{task_id}/questions")
def get_explorer_questions(request: Request, task_id: str, compact: bool = False) -> dict[str, Any]:
    """List all evaluated questions linked to history stores for ``task_id``."""
    wb = get_workbench(request)
    folder = explorer_service.resolve_task_folder(wb.root, wb.daily_reports, task_id)
    catalog = explorer_service.task_questions_catalog(folder)
    # The inspector reads items. Keep the full response and shared cache intact for other clients.
    if compact:
        return {key: value for key, value in catalog.items() if key != "questions"}
    return catalog


@router.get("/api/explorer/{task_id}/{store_id}/logs")
def get_explorer_task_logs(request: Request, task_id: str, store_id: str) -> dict[str, Any]:
    """Return bounded UTF-8 execution log slice for ``task_id``."""
    if store_id != "logs-only" and len(store_id) != 64:
        raise FileNotFoundError("未知的浏览器接口")
    wb = get_workbench(request)
    folder = explorer_service.resolve_task_folder(wb.root, wb.daily_reports, task_id)
    return explorer_service.log_page(folder, dict(request.query_params))


@router.post("/api/explorer/{task_id}/{store_id}/{operation}")
def post_explorer_task_read(
    request: Request,
    task_id: str,
    store_id: str,
    operation: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    """Execute one read-only snapshot or live backend query for ``task_id``/``store_id``."""
    wb = get_workbench(request)
    folder = explorer_service.resolve_task_folder(wb.root, wb.daily_reports, task_id)
    return explorer_service.task_read(folder, store_id, operation, body)
