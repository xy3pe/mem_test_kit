"""FastAPI application factory, lifecycle management, and static frontend hosting."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.gzip import GZipMiddleware

from mem_eval.sut.explorer_backends import local_url
from mem_eval_workbench.server.config import WorkbenchConfig
from mem_eval_workbench.server.errors import register_exception_handlers
from mem_eval_workbench.server.middleware import (
    SecurityMiddleware,
    file_etag,
    safe_resolve_subpath,
)
from mem_eval_workbench.server.routes import (
    daily,
    eval_sets,
    health,
    ops,
    profiles,
    storage,
    tasks,
)
from mem_eval_workbench.server.routes.deps import WorkbenchState, etag_response, get_workbench
from mem_eval_workbench.server.services import (
    daily_schedule,
    daily_trigger_service,
    task_service,
)

logger = logging.getLogger(__name__)

_STATIC_MIME_MAP: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _mime_for_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _STATIC_MIME_MAP:
        return _STATIC_MIME_MAP[suffix]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


_ASSET_HREF_RE = re.compile(r'((?:href|src)=")/static/((?:styles|js)/[^"?]+)(")')
_ASSET_VER_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


def _frontend_asset_version(frontend_dir: Path) -> str:
    digest = hashlib.sha256()
    count = 0
    for path in sorted(frontend_dir.rglob("*")):
        if path.is_file() and path.suffix in {".js", ".mjs", ".css", ".html"}:
            try:
                st = path.stat()
            except OSError:
                continue
            rel = path.relative_to(frontend_dir).as_posix()
            digest.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode())
            count += 1
    return digest.hexdigest()[:12] if count else "0"


def _serve_static_file(
    request: Request,
    root: Path,
    rel_path: str,
    *,
    versioned: bool = False,
) -> Response:
    target = safe_resolve_subpath(root, rel_path)
    if not target.is_file():
        raise FileNotFoundError("静态资源不存在")
    etag = file_etag(target.stat())
    if target.suffix.lower() == ".html":
        cache_ctrl = "private, no-cache"
    elif versioned or "v" in request.query_params:
        cache_ctrl = "private, max-age=86400, immutable"
    else:
        cache_ctrl = "private, no-cache"
    return etag_response(
        request,
        target.read_bytes(),
        _mime_for_path(target),
        etag=etag,
        cache_control=cache_ctrl,
    )


def _register_frontend_routes(app: FastAPI, asset_version: str) -> None:
    @app.get("/", include_in_schema=False)
    def serve_index(request: Request) -> Response:
        wb = get_workbench(request)
        target = safe_resolve_subpath(wb.frontend_dir, "index.html")
        if not target.is_file():
            raise FileNotFoundError("静态资源不存在")
        raw_html = target.read_text(encoding="utf-8")
        stamped = _ASSET_HREF_RE.sub(
            rf"\1/static/v/{asset_version}/\2\3",
            raw_html,
        ).encode("utf-8")
        etag = file_etag(target.stat(), suffix=asset_version)
        return etag_response(
            request,
            stamped,
            "text/html; charset=utf-8",
            etag=etag,
            cache_control="private, no-cache",
        )

    @app.get("/static/v/{asset_ver}/{asset_path:path}", include_in_schema=False)
    def serve_versioned_static(request: Request, asset_ver: str, asset_path: str) -> Response:
        if not _ASSET_VER_RE.fullmatch(asset_ver):
            raise FileNotFoundError("静态资源不存在")
        wb = get_workbench(request)
        return _serve_static_file(request, wb.frontend_dir, asset_path, versioned=True)

    @app.get("/static/{asset_path:path}", include_in_schema=False)
    def serve_static(request: Request, asset_path: str) -> Response:
        wb = get_workbench(request)
        return _serve_static_file(request, wb.frontend_dir, asset_path)

    @app.get("/explorer", include_in_schema=False)
    @app.get("/explorer/", include_in_schema=False)
    def serve_explorer_index(request: Request) -> Response:
        wb = get_workbench(request)
        return _serve_static_file(request, wb.frontend_dir / "explorer", "index.html")

    @app.get("/explorer/static/{asset_path:path}", include_in_schema=False)
    def serve_explorer_static(request: Request, asset_path: str) -> Response:
        wb = get_workbench(request)
        return _serve_static_file(request, wb.frontend_dir / "explorer", asset_path)

    @app.get("/explorer/styles/{asset_path:path}", include_in_schema=False)
    def serve_explorer_styles(request: Request, asset_path: str) -> Response:
        wb = get_workbench(request)
        return _serve_static_file(request, wb.frontend_dir / "explorer" / "styles", asset_path)

    @app.get("/explorer/js/{asset_path:path}", include_in_schema=False)
    def serve_explorer_js(request: Request, asset_path: str) -> Response:
        wb = get_workbench(request)
        return _serve_static_file(request, wb.frontend_dir / "explorer" / "js", asset_path)


def _build_workbench_state(config: WorkbenchConfig) -> WorkbenchState:
    root = config.resolved_root()
    root.mkdir(parents=True, exist_ok=True)
    sut = config.resolved_sut()
    revision = task_service.sut_revision(sut)
    tags = task_service.sut_tags(sut, revision)
    explorer_mcp = local_url(config.explorer_mcp_url, "http") if config.explorer_mcp_url else ""
    return WorkbenchState(
        config=config,
        bench=config.resolved_bench(),
        sut=sut,
        root=root,
        daily_reports=config.resolved_daily_reports(),
        kit_root=config.resolved_kit_root(),
        frontend_dir=config.resolved_frontend_dir(),
        revision=revision,
        tags=tags,
        credential=config.effective_credential(),
        explorer_mcp=explorer_mcp,
    )


def create_app(config: WorkbenchConfig) -> FastAPI:
    """Create and configure the FastAPI Workbench application."""
    state = _build_workbench_state(config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        scheduler: daily_schedule.DailyScheduler | None = None
        if config.enable_scheduler:
            scheduler = daily_schedule.DailyScheduler(
                state.daily_reports,
                lambda cfg: daily_trigger_service.start_daily_run(
                    state.daily_reports,
                    cfg,
                    daily_trigger_service.DailyRunLaunchContext(
                        bench=state.bench,
                        kit=state.kit_root,
                        sut=state.sut,
                        triggered_by="scheduler",
                        trigger_source=cfg["trigger_source"],
                        credential=state.credential,
                    ),
                ),
            )
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.stop()

    app = FastAPI(
        title="Mem Eval Workbench",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.workbench = state
    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.add_middleware(SecurityMiddleware, config=config)
    register_exception_handlers(app)

    app.include_router(health.router)
    app.include_router(ops.router)
    app.include_router(eval_sets.router)
    app.include_router(profiles.router)
    app.include_router(storage.router)
    app.include_router(tasks.router)
    app.include_router(daily.router)
    _register_frontend_routes(app, _frontend_asset_version(state.frontend_dir))
    return app
