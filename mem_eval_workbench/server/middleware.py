"""Security headers, request IDs, same-origin CSRF enforcement, ETag & path traversal guards."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from mem_eval_workbench.server.config import WorkbenchConfig
from mem_eval_workbench.server.errors import InvalidPathError, error_response

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
REMOTE_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
HEALTH_PATHS = frozenset({"/healthz", "/readyz"})
REPORT_PREFIXES = (
    "/reports/",
    "/daily-reports/",
    "/diffs/",
    "/daily-diffs/",
    "/task-vs-daily-diff/",
    "/comparisons/",
)

WORKBENCH_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)
EXPLORER_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'self'"
)
REPORT_CSP = (
    "sandbox allow-scripts allow-downloads allow-popups allow-popups-to-escape-sandbox; "
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "img-src data:; frame-ancestors 'self'"
)


def resolve_request_id(header_value: str | None) -> str:
    """Validate incoming X-Request-ID or generate a fresh 16-hex identifier."""
    candidate = (header_value or "").strip()
    if candidate and REQUEST_ID_RE.fullmatch(candidate):
        return candidate
    return uuid4().hex[:16]


def extract_remote_user(request: Request, config: WorkbenchConfig) -> str:
    """Read trusted X-Remote-User only when public_origin reverse proxy is configured."""
    if not config.public_origin:
        return ""
    raw = (request.headers.get("X-Remote-User") or "").strip()
    return raw if REMOTE_USER_RE.fullmatch(raw) else ""


def safe_resolve_under(root: Path, *parts: str) -> Path:
    """Resolve ``parts`` strictly beneath ``root``, rejecting traversal and escapes."""
    base = Path(root).resolve()
    candidate = base
    for raw_part in parts:
        part = str(raw_part or "")
        invalid = not part or part in {".", ".."} or "\x00" in part
        has_sep = "/" in part or "\\" in part
        if invalid or has_sep:
            raise InvalidPathError("非法路径片段")
        candidate = candidate / part
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base):
        raise InvalidPathError("路径越界")
    return resolved


def safe_resolve_subpath(root: Path, rel_path: str) -> Path:
    """Resolve a slash-separated relative path strictly beneath ``root``."""
    raw = str(rel_path or "")
    if not raw or raw.startswith(("/", "\\")) or "\x00" in raw:
        raise InvalidPathError("非法相对路径")
    segments = [seg for seg in raw.split("/") if seg != ""]
    if not segments:
        raise InvalidPathError("非法相对路径")
    return safe_resolve_under(root, *segments)


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return True when ``If-None-Match`` matches ``etag`` (weak or strong)."""
    if not if_none_match or not etag:
        return False
    target = etag.strip().removeprefix("W/").strip()
    for token in if_none_match.split(","):
        cand = token.strip()
        if cand == "*":
            return True
        if cand.removeprefix("W/").strip() == target:
            return True
    return False


def file_etag(stat_result: os.stat_result, suffix: str = "") -> str:
    """Compute a deterministic strong ETag from file stat metadata."""
    tag = f"{stat_result.st_mtime_ns:x}-{stat_result.st_size:x}"
    if suffix:
        tag = f"{tag}-{suffix}"
    return f'"{tag}"'


def bytes_etag(data: bytes) -> str:
    """Compute a deterministic strong ETag from raw bytes."""
    return f'"{hashlib.sha256(data).hexdigest()[:24]}"'


def select_csp(path: str) -> str:
    """Select the appropriate Content-Security-Policy for the requested path."""
    if path == "/explorer" or path.startswith("/explorer/"):
        return EXPLORER_CSP
    if path.startswith(REPORT_PREFIXES):
        return REPORT_CSP
    return WORKBENCH_CSP


def apply_security_headers(response: Response, path: str, request_id: str) -> Response:
    """Attach security headers, CSP, and X-Request-ID to ``response``."""
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("Content-Security-Policy", select_csp(path))
    response.headers.setdefault("Cache-Control", "no-store")
    return response


class SecurityMiddleware(BaseHTTPMiddleware):
    """Enforce Host/Origin allowlists, request IDs, and security headers."""

    def __init__(self, app: ASGIApp, config: WorkbenchConfig) -> None:
        super().__init__(app)
        self._config = config
        self._allowed_hosts, self._allowed_origins = config.allowed_hosts_and_origins()

    def _check_access(self, request: Request, request_id: str) -> Response | None:
        path = request.url.path
        if path in HEALTH_PATHS:
            return None
        host = (request.headers.get("Host") or "").strip()
        if host and host not in self._allowed_hosts:
            return error_response(403, "host_forbidden", "仅限授权入口访问", request_id)
        origin = request.headers.get("Origin")
        is_explorer = path == "/explorer" or path.startswith(("/explorer/", "/api/explorer"))
        if is_explorer and origin is not None and origin not in self._allowed_origins:
            return error_response(403, "origin_forbidden", "仅限同源页面访问", request_id)
        if request.method in MUTATING_METHODS and origin not in self._allowed_origins:
            return error_response(403, "origin_forbidden", "仅接受同源页面发起写操作", request_id)
        return None

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = resolve_request_id(request.headers.get("X-Request-ID"))
        request.state.request_id = request_id
        rejected = self._check_access(request, request_id)
        if rejected is not None:
            return apply_security_headers(rejected, request.url.path, request_id)
        response = await call_next(request)
        return apply_security_headers(response, request.url.path, request_id)
