"""Routes for SystemProfiles, ModelProfiles, Canonical method resolution, and SDK/Canvas tools."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request, Response, status

from mem_eval_workbench.server.routes.deps import etag_response, get_workbench, remote_user
from mem_eval_workbench.server.schemas.profiles import (
    CanonicalFromSdkRequest,
    CanonicalFromYamlRequest,
    CanonicalResolveRequest,
    MemoryProfileConvertRequest,
    ModelProfileSaveRequest,
    SystemProfileSaveRequest,
    SystemProfileTextRequest,
)
from mem_eval_workbench.server.services import (
    canvas_service,
    daily_schedule,
    environment_service,
    model_profiles,
    native_profiles,
    sdk_profile_service,
    system_profiles,
    task_service,
    task_store,
)

router = APIRouter(tags=["profiles"])


@router.post("/api/memory-profile/convert")
def post_memory_profile_convert(body: MemoryProfileConvertRequest) -> dict[str, Any]:
    """Convert bidirectionally between SDK YAML and structured profile dict."""
    return sdk_profile_service.convert(body.model_dump(exclude_none=True))


@router.post("/api/memory-config/validate")
def post_memory_config_validate(body: dict[str, Any]) -> dict[str, Any]:
    """Validate an Agent Memory configuration payload."""
    return task_service.validate_memory_config(body)


@router.get("/api/canonical-profile/catalog")
def get_canonical_catalog(request: Request) -> Response:
    """Return cached canonical method/canvas catalog with ETag support."""
    wb = get_workbench(request)
    data, etag = canvas_service.get_cached_canonical_catalog(wb.sut, wb.kit_root)
    return etag_response(request, data, "application/json; charset=utf-8", etag=etag)


@router.get("/api/canonical-profile/source-fields")
def get_canonical_source_fields(request: Request) -> dict[str, Any]:
    """Return AST-indexed SUT source config parameter reads."""
    wb = get_workbench(request)
    return canvas_service.source_parameter_reads(wb.sut, wb.revision)


@router.post("/api/canonical-profile/resolve")
def post_canonical_resolve(request: Request, body: CanonicalResolveRequest) -> dict[str, Any]:
    """Resolve canonical method settings and compute system config fingerprint."""
    wb = get_workbench(request)
    return canvas_service.resolve_canonical_payload(
        wb.sut,
        body.model_dump(exclude_none=True),
        system_profiles.compute_system_config_fingerprint,
    )


@router.post("/api/canonical-profile/from-yaml")
def post_canonical_from_yaml(request: Request, body: CanonicalFromYamlRequest) -> dict[str, Any]:
    """Import canonical method settings from native YAML."""
    wb = get_workbench(request)
    return canvas_service.resolve_from_yaml(
        wb.sut,
        body.model_dump(exclude_none=True),
        system_profiles.compute_system_config_fingerprint,
    )


@router.post("/api/canonical-profile/from-sdk")
def post_canonical_from_sdk(request: Request, body: CanonicalFromSdkRequest) -> dict[str, Any]:
    """Import canonical method settings from an SDK profile object."""
    wb = get_workbench(request)
    return canvas_service.resolve_from_sdk(
        wb.sut,
        body.model_dump(exclude_none=True),
        system_profiles.compute_system_config_fingerprint,
    )


@router.get("/api/model-profiles")
@router.get("/api/profiles/models")
def get_model_profiles(request: Request) -> dict[str, Any]:
    """List saved ModelProfiles."""
    wb = get_workbench(request)
    items = model_profiles.list_model_profiles(wb.root, kit=wb.kit_root, bench=wb.bench)
    return {"profiles": items}


@router.post("/api/model-profiles", status_code=status.HTTP_201_CREATED)
def post_create_model_profile(request: Request, body: ModelProfileSaveRequest) -> dict[str, Any]:
    """Create a new ModelProfile."""
    wb = get_workbench(request)
    return model_profiles.save_model_profile(
        wb.root,
        body.model_dump(exclude_none=True),
        model_profiles.ModelProfileSaveOptions(
            kit=wb.kit_root,
            bench=wb.bench,
            created_by=remote_user(request),
        ),
    )


@router.get("/api/model-profiles/{profile_id}")
def get_model_profile(request: Request, profile_id: str) -> dict[str, Any]:
    """Fetch one ModelProfile by ID."""
    wb = get_workbench(request)
    return model_profiles.get_model_profile(wb.root, profile_id, kit=wb.kit_root, bench=wb.bench)


@router.post("/api/model-profiles/{profile_id}")
def post_update_model_profile(
    request: Request,
    profile_id: str,
    body: ModelProfileSaveRequest,
) -> dict[str, Any]:
    """Update an existing ModelProfile by ID."""
    wb = get_workbench(request)
    return model_profiles.save_model_profile(
        wb.root,
        body.model_dump(exclude_none=True),
        model_profiles.ModelProfileSaveOptions(
            profile_id=profile_id,
            kit=wb.kit_root,
            bench=wb.bench,
            created_by=remote_user(request),
        ),
    )


@router.delete("/api/model-profiles/{profile_id}")
@router.post("/api/model-profiles/{profile_id}/delete")
def delete_model_profile(request: Request, profile_id: str) -> dict[str, Any]:
    """Delete a ModelProfile by ID."""
    wb = get_workbench(request)
    return model_profiles.delete_model_profile(wb.root, profile_id, kit=wb.kit_root, bench=wb.bench)


@router.get("/api/system-profiles/diff")
def get_system_profiles_diff(
    request: Request,
    a: str = Query(default=""),
    b: str = Query(default=""),
) -> dict[str, Any]:
    """Diff two SystemProfiles by ID."""
    if not a.strip() or not b.strip():
        raise ValueError("请指定两份需要对比的记忆方案 ID（a 与 b）")
    wb = get_workbench(request)
    return system_profiles.diff_system_profiles(wb.root, a.strip(), b.strip(), kit=wb.kit_root)


@router.post("/api/system-profiles/text")
def post_system_profile_text(request: Request, body: SystemProfileTextRequest) -> dict[str, Any]:
    """Convert between native YAML text and validated SystemProfile draft."""
    wb = get_workbench(request)
    raw = body.model_dump(exclude_none=True)
    if "yaml" in raw:
        profile = system_profiles.parse_system_profile_yaml(
            raw["yaml"],
            subject=body.subject,
            access_mode=body.access_mode,
        )
    else:
        draft = raw.get("profile")
        if not isinstance(draft, dict):
            raise ValueError("请选择原生 YAML 或画布方案")
        extra_specs = canvas_service.load_sut_schema(wb.sut).get("parameters")
        validated = system_profiles.validate_system_profile(
            {**draft, "name": draft.get("name") or "未命名方案"},
            extra_specs=extra_specs,
        )
        profile = {**draft, **validated}
    doc = native_profiles.validate(
        system_profiles.native_document(profile, wb.sut),
        profile["subject_id"],
    )
    profile["native_config"] = doc
    profile["source_method"] = profile["method"]
    return {"yaml": native_profiles.dump(doc), "profile": profile}


@router.get("/api/system-profiles")
@router.get("/api/profiles/systems")
def get_system_profiles(
    request: Request,
    subject_id: str | None = Query(default=None),
    routine_only: bool = Query(default=False),
) -> dict[str, Any]:
    """List saved SystemProfiles with optional subject and routine filters."""
    wb = get_workbench(request)
    items = system_profiles.list_system_profiles(
        wb.root,
        kit=wb.kit_root,
        subject_id=(subject_id or "").strip() or None,
        routine_only=routine_only,
    )
    return {"profiles": items}


@router.post("/api/system-profiles", status_code=status.HTTP_201_CREATED)
def post_create_system_profile(request: Request, body: SystemProfileSaveRequest) -> dict[str, Any]:
    """Create a new SystemProfile and synchronize daily schedule routine targets."""
    wb = get_workbench(request)
    extra_specs = canvas_service.load_sut_schema(wb.sut).get("parameters")
    saved = system_profiles.save_system_profile(
        wb.root,
        body.model_dump(exclude_none=True),
        system_profiles.SystemProfileSaveOptions(
            kit=wb.kit_root,
            sut=wb.sut,
            created_by=remote_user(request),
            extra_specs=extra_specs,
        ),
    )
    if saved.get("daily_routine"):
        daily_schedule.sync_schedule_routine_targets(
            wb.daily_reports,
            added_target_id=saved.get("routine_target_id"),
        )
    return saved


@router.get("/api/system-profiles/{profile_id}")
def get_system_profile(request: Request, profile_id: str) -> dict[str, Any]:
    """Fetch a single SystemProfile by ID."""
    wb = get_workbench(request)
    return system_profiles.get_system_profile(wb.root, profile_id, kit=wb.kit_root)


@router.post("/api/system-profiles/{profile_id}")
def post_update_system_profile(
    request: Request,
    profile_id: str,
    body: SystemProfileSaveRequest,
) -> dict[str, Any]:
    """Update an existing SystemProfile by ID and synchronize schedule targets."""
    wb = get_workbench(request)
    prev_tid = ""
    try:
        prev = system_profiles.get_system_profile(wb.root, profile_id, kit=wb.kit_root)
        prev_tid = str(prev.get("routine_target_id") or "")
    except FileNotFoundError:
        prev_tid = ""
    extra_specs = canvas_service.load_sut_schema(wb.sut).get("parameters")
    saved = system_profiles.save_system_profile(
        wb.root,
        body.model_dump(exclude_none=True),
        system_profiles.SystemProfileSaveOptions(
            profile_id=profile_id,
            kit=wb.kit_root,
            sut=wb.sut,
            created_by=remote_user(request),
            extra_specs=extra_specs,
        ),
    )
    if saved.get("daily_routine"):
        daily_schedule.sync_schedule_routine_targets(
            wb.daily_reports,
            added_target_id=saved.get("routine_target_id"),
        )
    elif prev_tid:
        daily_schedule.sync_schedule_routine_targets(
            wb.daily_reports,
            removed_target_id=prev_tid,
        )
    return saved


@router.delete("/api/system-profiles/{profile_id}")
@router.post("/api/system-profiles/{profile_id}/delete")
def delete_system_profile(request: Request, profile_id: str) -> dict[str, Any]:
    """Delete a SystemProfile and remove its routine target from saved schedules."""
    wb = get_workbench(request)
    prev = system_profiles.get_system_profile(wb.root, profile_id, kit=wb.kit_root)
    res = system_profiles.delete_system_profile(wb.root, profile_id, kit=wb.kit_root)
    removed_tid = str(prev.get("routine_target_id") or profile_id)
    for leg in task_store.list_routine_configs(wb.root):
        if leg.get("routine_target_id") == removed_tid:
            task_store.set_daily_routine(task_store.task_dir(wb.root, leg["id"]), False)
    daily_schedule.sync_schedule_routine_targets(wb.daily_reports, removed_target_id=removed_tid)
    return res


@router.get("/api/profiles/sdk")
def get_sdk_profile_catalog() -> dict[str, Any]:
    """Return SDK profile catalog metadata."""
    return sdk_profile_service.catalog()


@router.get("/api/profiles/canvas")
def get_canvas_profile_catalog(request: Request) -> Response:
    """Alias returning the canonical canvas catalog."""
    return get_canonical_catalog(request)


@router.get("/api/profiles/environments")
def get_profile_environments(request: Request) -> dict[str, Any]:
    """Return available execution environments for profile configuration."""
    wb = get_workbench(request)
    return environment_service.inventory(wb.bench, kit_root=wb.kit_root)
