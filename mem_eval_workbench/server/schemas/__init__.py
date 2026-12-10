"""Pydantic v2 request and response schemas for the Workbench API."""

from __future__ import annotations

from mem_eval_workbench.server.schemas.common import (
    DeleteResponse,
    ErrorDetail,
    ErrorEnvelope,
    HealthResponse,
    ReadinessResponse,
)
from mem_eval_workbench.server.schemas.daily import (
    DailyRunDeleteRequest,
    DailyRunStartRequest,
    DailyScheduleSaveRequest,
    ResolveRefRequest,
)
from mem_eval_workbench.server.schemas.eval_sets import (
    EvalSetCreateRequest,
    EvalSetPreviewRequest,
)
from mem_eval_workbench.server.schemas.ops import (
    AlertPolicyRequest,
    CacheDefaultsUpdateRequest,
    MaintenancePruneRequest,
)
from mem_eval_workbench.server.schemas.profiles import (
    CanonicalFromSdkRequest,
    CanonicalFromYamlRequest,
    CanonicalResolveRequest,
    MemoryProfileConvertRequest,
    ModelProfileSaveRequest,
    SystemProfileSaveRequest,
    SystemProfileTextRequest,
)
from mem_eval_workbench.server.schemas.tasks import (
    LaunchRequest,
    SweepPreviewRequest,
    TaskCreateRequest,
    TaskRoutineRequest,
    TaskSaveRequest,
    TaskStartRequest,
)

__all__ = [
    "AlertPolicyRequest",
    "CacheDefaultsUpdateRequest",
    "CanonicalFromSdkRequest",
    "CanonicalFromYamlRequest",
    "CanonicalResolveRequest",
    "DailyRunDeleteRequest",
    "DailyRunStartRequest",
    "DailyScheduleSaveRequest",
    "DeleteResponse",
    "ErrorDetail",
    "ErrorEnvelope",
    "EvalSetCreateRequest",
    "EvalSetPreviewRequest",
    "HealthResponse",
    "LaunchRequest",
    "MaintenancePruneRequest",
    "MemoryProfileConvertRequest",
    "ModelProfileSaveRequest",
    "ReadinessResponse",
    "ResolveRefRequest",
    "SweepPreviewRequest",
    "SystemProfileSaveRequest",
    "SystemProfileTextRequest",
    "TaskCreateRequest",
    "TaskRoutineRequest",
    "TaskSaveRequest",
    "TaskStartRequest",
]
