"""FastAPI application factory, lifecycle management, and static frontend hosting."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.gzip import GZipMiddleware

from mem_eval.sut.explorer_backends import local_url
from mem_eval_workbench.daily.routine_origin import TRIGGER_SCHEDULE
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
    routines,
    storage,
    tasks,
)
from mem_eval_workbench.server.routes.deps import WorkbenchState, etag_response, get_workbench
from mem_eval_workbench.server.services import (
    daily_trigger_service,
    routine_plans,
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
_SNAPSHOT_SUFFIXES = frozenset({".js", ".mjs", ".css", ".html", ".svg", ".json"})


@dataclass(frozen=True)
class _FrontendAssetSnapshot:
    version: str
    index_html: bytes
    index_etag: str
    files: dict[str, tuple[bytes, str, str]]


def _build_frontend_snapshot(frontend_dir: Path) -> _FrontendAssetSnapshot:
    root = frontend_dir.resolve()
    version_hash = hashlib.sha256()
    files: dict[str, tuple[bytes, str, str]] = {}
    hashed_count = 0
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in _SNAPSHOT_SUFFIXES:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            rel = path.relative_to(root).as_posix()
            content_sha = hashlib.sha256(data).hexdigest()
            files[rel] = (data, _mime_for_path(path), f'W/"{content_sha[:16]}"')
            if path.suffix.lower() in {".js", ".mjs", ".css", ".html"}:
                version_hash.update(f"{rel}:{content_sha}\n".encode())
                hashed_count += 1
    version = version_hash.hexdigest()[:12] if hashed_count else "0"
    raw_index = files.get("index.html", (b"", "", ""))[0]
    if raw_index:
        stamped = _ASSET_HREF_RE.sub(
            rf"\1/static/v/{version}/\2\3",
            raw_index.decode("utf-8"),
        ).encode("utf-8")
        index_etag = f'W/"{hashlib.sha256(stamped).hexdigest()[:16]}"'
    else:
        stamped = b""
        index_etag = ""
    return _FrontendAssetSnapshot(
        version=version,
        index_html=stamped,
        index_etag=index_etag,
        files=files,
    )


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
        cache_ctrl = "private, max-age=31536000, immutable"
    else:
        cache_ctrl = "private, no-cache"
    return etag_response(
        request,
        target.read_bytes(),
        _mime_for_path(target),
        etag=etag,
        cache_control=cache_ctrl,
    )


def _register_frontend_routes(app: FastAPI, snapshot: _FrontendAssetSnapshot) -> None:
    @app.get("/", include_in_schema=False)
    def serve_index(request: Request) -> Response:
        if not snapshot.index_html:
            raise FileNotFoundError("静态资源不存在")
        return etag_response(
            request,
            snapshot.index_html,
            "text/html; charset=utf-8",
            etag=snapshot.index_etag,
            cache_control="private, no-cache",
        )

    @app.get("/static/v/{asset_ver}/{asset_path:path}", include_in_schema=False)
    def serve_versioned_static(request: Request, asset_ver: str, asset_path: str) -> Response:
        if asset_ver != snapshot.version:
            raise FileNotFoundError("静态资源版本已过期")
        wb = get_workbench(request)
        target = safe_resolve_subpath(wb.frontend_dir, asset_path)
        rel = target.relative_to(wb.frontend_dir.resolve()).as_posix()
        entry = snapshot.files.get(rel)
        if entry is not None:
            data, media_type, etag = entry
            cache_ctrl = (
                "private, no-cache"
                if target.suffix.lower() == ".html"
                else "private, max-age=31536000, immutable"
            )
            return etag_response(
                request,
                data,
                media_type,
                etag=etag,
                cache_control=cache_ctrl,
            )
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
        scheduler: routine_plans.RoutineScheduler | None = None
        if config.enable_scheduler:
            scheduler = routine_plans.RoutineScheduler(
                state.daily_reports,
                lambda plan_id, payload: daily_trigger_service.start_daily_run(
                    state.daily_reports,
                    payload,
                    daily_trigger_service.DailyRunLaunchContext(
                        bench=state.bench,
                        kit=state.kit_root,
                        sut=state.sut,
                        triggered_by="scheduler",
                        routine_plan=plan_id,
                        trigger=TRIGGER_SCHEDULE,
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
    app.include_router(routines.router)
    _register_frontend_routes(app, _build_frontend_snapshot(state.frontend_dir))
    return app
