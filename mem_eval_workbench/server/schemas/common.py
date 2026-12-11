"""Common response envelopes and health check models."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ErrorDetail(BaseModel):
    """Structured error body inside ``ErrorEnvelope``."""

    code: str
    message: str
    request_id: str = ""


class ErrorEnvelope(BaseModel):
    """Unified HTTP error JSON envelope."""

    error: ErrorDetail


class HealthResponse(BaseModel):
    """Liveness probe response."""

    status: str = "ok"


class ReadinessResponse(BaseModel):
    """Readiness probe response with directory and disk checks."""

    status: str
    checks: dict[str, Any] = Field(default_factory=dict)


class DeleteResponse(BaseModel):
    """Standard deletion confirmation payload."""

    deleted: bool = True
    id: str = ""
