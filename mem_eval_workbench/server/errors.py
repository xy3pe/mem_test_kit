"""Unified HTTP error envelope and FastAPI exception handlers."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from mem_eval.common.errors import ConfigError, LockConflictError
from mem_eval.sut.explorer_backends import BackendError

logger = logging.getLogger(__name__)


class WorkbenchError(Exception):
    """Base HTTP-mapped domain error for the workbench server."""

    status_code: int = 400
    code: str = "bad_request"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class NotFoundError(WorkbenchError):
    """Requested resource does not exist (HTTP 404)."""

    status_code = 404
    code = "not_found"


class ConflictError(WorkbenchError):
    """Resource state conflict or lock contention (HTTP 409)."""

    status_code = 409
    code = "conflict"


class OriginForbiddenError(WorkbenchError):
    """Host or Origin check rejected the request (HTTP 403)."""

    status_code = 403
    code = "forbidden"


class InvalidPathError(WorkbenchError):
    """Path traversal or malformed path segment rejected (HTTP 400)."""

    status_code = 400
    code = "invalid_path"


def request_id_from_request(request: Request) -> str:
    """Read request_id attached by middleware or fall back to empty string."""
    return str(getattr(request.state, "request_id", "") or "")


def error_response(
    status_code: int,
    code: str,
    message: str,
    request_id: str = "",
) -> JSONResponse:
    """Build the unified JSON error envelope."""
    payload: dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
            "request_id": request_id,
        }
    }
    headers = {"X-Request-ID": request_id} if request_id else {}
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


def _status_to_code(status_code: int) -> str:
    mapping = {
        400: "bad_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        405: "method_not_allowed",
        409: "conflict",
        413: "payload_too_large",
        422: "validation_error",
        503: "service_unavailable",
    }
    return mapping.get(status_code, "http_error")


def register_exception_handlers(app: FastAPI) -> None:
    """Attach unified error envelope exception handlers to ``app``."""

    @app.exception_handler(WorkbenchError)
    async def handle_workbench_error(request: Request, exc: WorkbenchError) -> JSONResponse:
        return error_response(
            exc.status_code,
            exc.code,
            exc.message,
            request_id_from_request(request),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc", ()))
        msg = str(first.get("msg") or "请求参数校验失败")
        detail = f"{loc}: {msg}" if loc else msg
        return error_response(422, "validation_error", detail, request_id_from_request(request))

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        return error_response(
            exc.status_code,
            _status_to_code(exc.status_code),
            str(exc.detail or "请求失败"),
            request_id_from_request(request),
        )

    @app.exception_handler(LockConflictError)
    async def handle_lock_conflict(request: Request, exc: LockConflictError) -> JSONResponse:
        return error_response(409, "conflict", str(exc), request_id_from_request(request))

    @app.exception_handler(FileNotFoundError)
    async def handle_file_not_found(request: Request, exc: FileNotFoundError) -> JSONResponse:
        msg = str(exc).strip() or "所选任务、记录或资源尚不存在"
        return error_response(404, "not_found", msg, request_id_from_request(request))

    @app.exception_handler(BackendError)
    async def handle_backend_error(request: Request, exc: BackendError) -> JSONResponse:
        return error_response(
            503, "backend_unavailable", str(exc), request_id_from_request(request)
        )

    @app.exception_handler(ConfigError)
    async def handle_config_error(request: Request, exc: ConfigError) -> JSONResponse:
        return error_response(400, "config_error", str(exc), request_id_from_request(request))

    @app.exception_handler(ValueError)
    async def handle_value_error(request: Request, exc: ValueError) -> JSONResponse:
        return error_response(400, "bad_request", str(exc), request_id_from_request(request))

    @app.exception_handler(TypeError)
    async def handle_type_error(request: Request, exc: TypeError) -> JSONResponse:
        return error_response(400, "bad_request", str(exc), request_id_from_request(request))

    @app.exception_handler(KeyError)
    async def handle_key_error(request: Request, exc: KeyError) -> JSONResponse:
        return error_response(
            400, "bad_request", f"缺少字段: {exc}", request_id_from_request(request)
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        req_id = request_id_from_request(request)
        logger.exception("Unhandled workbench error request_id=%s: %s", req_id, exc)
        return error_response(500, "internal_error", "服务端内部错误，请稍后重试", req_id)
