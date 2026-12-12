"""Task CRUD, launch, defaults, logs/artifacts, and task report/diff/comparison routes."""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, Query, Request, Response, status

from mem_eval_workbench.reporting.config_view import CONFIG_FILENAME
from mem_eval_workbench.reporting.daily_report import DATASET_LABELS, TASK_FAMILY_LABELS
from mem_eval_workbench.reporting.diff import (
    DiffHtmlOptions,
    DiffOptions,
    diff_runs,
    render_daily_diff_html,
    render_daily_diff_markdown,
)
from mem_eval_workbench.reporting.summary import build_task_comparison, render_daily_summary_html
from mem_eval_workbench.reporting.theme import sanitize_json_value
from mem_eval_workbench.server.middleware import (
    bytes_etag,
    etag_matches,
    file_etag,
    safe_resolve_under,
)
from mem_eval_workbench.server.routes.deps import (
    REPORT_EXT_MIME,
    SUBJECT_REPORT_ETAG,
    etag_response,
    get_workbench,
    inject_console_report_meta,
    remote_user,
    render_report_config_response,
)
from mem_eval_workbench.server.schemas.tasks import (
    LaunchRequest,
    SweepPreviewRequest,
    TaskCreateRequest,
    TaskRoutineRequest,
    TaskSaveRequest,
    TaskStartRequest,
)
from mem_eval_workbench.server.services import (
    daily_index,
    daily_trigger_service,
    explorer_service,
    model_profiles,
    routine_plans,
    sdk_profile_service,
    system_profiles,
    task_service,
    task_store,
)

router = APIRouter(tags=["tasks"])

_ALLOWED_LAUNCH_SVC_KEYS = frozenset(
    {
        "api_key",
        "qa_api_key",
        "judge_api_key",
        "embedding",
        "embedding_api_key",
        "reranker",
        "reranker_api_key",
    }
)


def _validate_service_keys(raw: Any, allowed: frozenset[str]) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or (set(raw) - allowed):
        raise ValueError("服务凭据格式无效")
    for val in raw.values():
        if not isinstance(val, str) or len(val) > 2048 or any(ord(ch) < 32 for ch in val):
            raise ValueError("服务凭据格式无效")
    return dict(raw)


@router.get("/api/defaults")
def get_defaults(request: Request) -> Response:
    """Return full workbench defaults payload with ETag."""
    wb = get_workbench(request)
    payload = {
        **task_service.defaults(
            wb.bench,
            cache=task_store.cache_defaults(wb.root),
            kit=wb.kit_root,
        ),
        "revision": wb.revision,
        "tags": wb.tags,
        "dataset_labels": DATASET_LABELS,
        "family_labels": TASK_FAMILY_LABELS,
        "sdk_profile": sdk_profile_service.catalog(),
        "key_available": bool(wb.credential),
        "current_user": remote_user(request),
        "max_concurrent": wb.config.max_concurrent,
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return etag_response(request, raw, "application/json; charset=utf-8", etag=bytes_etag(raw))


@router.get("/api/tasks")
def list_tasks(request: Request, standalone: bool = False) -> list[dict[str, Any]]:
    """List all tasks sorted newest first with matched daily baseline annotations."""
    wb = get_workbench(request)
    daily_cat: dict[str, Any] | None = None
    rows: list[dict[str, Any]] = []
    for path in wb.root.glob("*/task.json"):
        if not task_store.TASK_ID_RE.fullmatch(path.parent.name):
            continue
        if path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            doc = task_store.read_task(path.parent, check_report=False)
        except (OSError, ValueError):
            continue
        if standalone and (doc.get("daily_batch_id") or doc.get("daily_routine")):
            continue
        item = task_service.inspect_task(path.parent, snapshot=doc)
        if item.get("has_report"):
            if daily_cat is None:
                daily_cat = daily_index.daily_reports_catalog(wb.daily_reports)
            matched = daily_index.match_daily_baseline(path.parent, item, daily_cat)
            if matched is not None:
                item["matched_daily_baseline"] = matched
        rows.append(item)
    return sorted(rows, key=lambda t: (t.get("created", ""), t["id"]), reverse=True)


@router.post("/api/tasks", status_code=status.HTTP_201_CREATED)
def post_create_task(request: Request, body: TaskCreateRequest) -> dict[str, Any]:
    """Create a new draft task."""
    wb = get_workbench(request)
    created = task_service.create_task(
        wb.root,
        body.model_dump(exclude_none=True),
        task_service.TaskCreateOptions(
            bench=wb.bench,
            created_by=remote_user(request),
            allow_local_sut=wb.config.allow_local_sut,
            kit=wb.kit_root,
        ),
    )
    if created.get("daily_routine") and created.get("routine_target_id"):
        routine_plans.sync_routine_targets(
            wb.daily_reports,
            added_target_id=created["routine_target_id"],
        )
    return created


@router.get("/api/tasks/compare")
def get_tasks_compare(
    request: Request,
    ids: str = Query(default=""),
) -> dict[str, Any]:
    """Build structured JSON comparison across two or more completed tasks."""
    id_list = [part.strip() for part in ids.split(",") if part.strip()]
    if len(id_list) < 2:
        raise ValueError("请至少提供 2 个需要对比的任务 ID（?ids=id1,id2）")
    wb = get_workbench(request)
    selected = []
    for tid in id_list:
        folder = task_store.task_dir(wb.root, tid)
        task = task_store.read_task(folder)
        if not task["has_report"]:
            raise FileNotFoundError(f"任务 {tid} 尚未生成报告")
        selected.append((tid, task["config"]["name"], folder / "run"))
    return sanitize_json_value(build_task_comparison(selected))


@router.get("/api/tasks/{task_id}")
def get_task(request: Request, task_id: str) -> dict[str, Any]:
    """Inspect a single task by ID."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    item = task_service.inspect_task(folder, reports_root=wb.daily_reports)
    if item.get("has_report"):
        cat = daily_index.daily_reports_catalog(wb.daily_reports)
        matched = daily_index.match_daily_baseline(folder, item, cat)
        if matched is not None:
            item["matched_daily_baseline"] = matched
    return item


@router.post("/api/tasks/{task_id}/save")
def post_save_task(request: Request, task_id: str, body: TaskSaveRequest) -> dict[str, Any]:
    """Update a draft task configuration."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    return task_service.save_task(
        folder,
        body.model_dump(exclude_none=True),
        wb.bench,
        allow_local_sut=wb.config.allow_local_sut,
        kit=wb.kit_root,
    )


@router.post("/api/tasks/{task_id}/routine")
def post_task_routine(request: Request, task_id: str, body: TaskRoutineRequest) -> dict[str, Any]:
    """Toggle a draft task's daily routine enrollment."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    prev = task_store.read_task(folder)
    prev_tid = str(prev.get("routine_target_id") or "")
    updated = task_store.set_daily_routine(folder, body.enabled)
    routine_plans.sync_routine_targets(
        wb.daily_reports,
        added_target_id=updated.get("routine_target_id") if body.enabled else None,
        removed_target_id=prev_tid if not body.enabled else None,
    )
    return updated


@router.post("/api/tasks/{task_id}/start", status_code=status.HTTP_202_ACCEPTED)
def post_start_task(request: Request, task_id: str, body: TaskStartRequest) -> dict[str, Any]:
    """Start a draft task worker."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    existing = task_store.read_task(folder)
    cfg = task_service.config_from_json(
        body.config if body.config is not None else existing["config"],
        wb.bench,
        allow_local_sut=wb.config.allow_local_sut,
        kit=wb.kit_root,
    )
    key = body.key
    if len(key) > 2048 or any(ord(ch) < 32 for ch in key):
        raise ValueError("API Key 格式无效")
    endpoint = sdk_profile_service.llm_endpoint(cfg.get("sdk_profile"), cfg["endpoint"], os.environ)
    if not key and endpoint == task_service.default_task_config()["endpoint"]:
        key = wb.credential
    svc_keys = _validate_service_keys(body.service_keys, frozenset({"embedding", "reranker"}))
    return task_service.start_task(
        folder,
        task_service.TaskStartOptions(
            bench=wb.bench,
            sut=wb.sut,
            revision=wb.revision,
            config=cfg,
            key=key,
            service_keys=svc_keys,
            max_concurrent=wb.config.max_concurrent,
            kit=wb.kit_root,
            allow_local_sut=wb.config.allow_local_sut,
        ),
    )


@router.post("/api/tasks/{task_id}/stop")
@router.post("/api/tasks/{task_id}/cancel")
def post_stop_task(request: Request, task_id: str) -> dict[str, Any]:
    """Stop a running standalone or daily-bridged task."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    task_doc = task_store.read_task(folder)
    if task_doc.get("daily_batch_id"):
        daily_trigger_service.stop_daily_run(wb.daily_reports, task_doc["daily_batch_id"])
        return task_service.inspect_task(folder, reports_root=wb.daily_reports)
    return task_service.stop_task(folder)


@router.delete("/api/tasks/{task_id}")
@router.post("/api/tasks/{task_id}/delete")
def delete_task_route(request: Request, task_id: str) -> dict[str, Any]:
    """Delete a non-running task directory."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    prev = task_store.read_task(folder)
    prev_tid = str(prev.get("routine_target_id") or "") if prev.get("daily_routine") else ""
    removed = task_store.delete_task(folder)
    if prev_tid:
        routine_plans.sync_routine_targets(wb.daily_reports, removed_target_id=prev_tid)
    return removed


@router.get("/api/tasks/{task_id}/logs")
def get_task_logs(request: Request, task_id: str) -> dict[str, Any]:
    """Return bounded execution log slice for ``task_id``."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    return explorer_service.log_page(folder, dict(request.query_params))


@router.get("/api/tasks/{task_id}/artifacts")
def get_task_artifacts(request: Request, task_id: str) -> dict[str, Any]:
    """List generated artifact files under ``task_id/run``."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    return task_service.list_task_artifacts(folder)


@router.get("/api/tasks/{task_id}/reports")
def get_task_reports(request: Request, task_id: str) -> dict[str, Any]:
    """List available generated report files for ``task_id``."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    return task_service.list_task_reports(folder)


@router.post("/api/launch/sweep-preview")
def post_launch_sweep_preview(request: Request, body: SweepPreviewRequest) -> dict[str, Any]:
    """Preview 1D parameter sweep variants for a SystemProfile."""
    wb = get_workbench(request)
    base_pid = body.profile_id.strip()
    if not base_pid:
        raise ValueError("请选择一个基准记忆方案（profile_id）")
    base_prof = system_profiles.get_system_profile(wb.root, base_pid, kit=wb.kit_root)
    variants = system_profiles.preview_1d_sweep(base_prof, body.param_key, body.values)
    return {"base_profile_id": base_pid, "variants": variants}


@router.post("/api/launch")
def post_launch(request: Request, body: LaunchRequest, response: Response) -> dict[str, Any]:
    """Launch either a single task (201) or multi-profile comparison/sweep suite (202)."""
    wb = get_workbench(request)
    raw_pids = body.profile_ids
    if not raw_pids or not all(isinstance(x, str) and x.strip() for x in raw_pids):
        raise ValueError("请选择至少一个记忆方案（profile_ids）")
    pid_list = list(dict.fromkeys(x.strip() for x in raw_pids))
    sys_profs = [
        system_profiles.get_system_profile(wb.root, pid, kit=wb.kit_root) for pid in pid_list
    ]
    is_sweep = bool(isinstance(body.sweep, dict) and body.sweep.get("param_key"))
    if is_sweep and body.sweep is not None:
        if len(sys_profs) != 1:
            raise ValueError("1D 参数扫描仅支持基于单个基准记忆方案展开")
        variants = system_profiles.preview_1d_sweep(
            sys_profs[0],
            str(body.sweep.get("param_key") or ""),
            body.sweep.get("values"),
        )
        sys_profs = [v["profile"] for v in variants]
    svc_keys = _validate_service_keys(body.service_keys, _ALLOWED_LAUNCH_SVC_KEYS)
    user = remote_user(request)
    if len(sys_profs) == 1:
        mp_id = body.model_profile_id or sys_profs[0].get("preferred_model_profile_id")
        mod_prof = (
            model_profiles.get_model_profile(
                wb.root, str(mp_id).strip(), kit=wb.kit_root, bench=wb.bench
            )
            if mp_id
            else model_profiles.list_model_profiles(wb.root, kit=wb.kit_root, bench=wb.bench)[0]
        )
        started = task_service.launch_from_profile(
            wb.root,
            task_service.ProfileLaunchOptions(
                bench=wb.bench,
                sut=wb.sut,
                revision=wb.revision,
                system_profile=sys_profs[0],
                model_profile=mod_prof,
                sample=body.sample,
                sut_source_cfg=body.sut_source,
                runtime=body.runtime,
                service_keys=svc_keys,
                credential=wb.credential,
                created_by=user,
                max_concurrent=wb.config.max_concurrent,
                allow_local_sut=wb.config.allow_local_sut,
                name_override=body.name,
                kit=wb.kit_root,
            ),
        )
        response.status_code = status.HTTP_201_CREATED
        return {"mode": "single", "task": started}
    batch = daily_trigger_service.launch_profile_suite(
        wb.daily_reports,
        list(sys_profs),
        daily_trigger_service.DailyRunLaunchContext(
            bench=wb.bench,
            kit=wb.kit_root,
            sut=wb.sut,
            triggered_by=user or "console",
            credential=wb.credential,
            is_sweep=is_sweep,
            deadline_at=body.deadline_at,
            task_root=wb.root,
            allow_local_sut=wb.config.allow_local_sut,
        ),
        spec=daily_trigger_service.ProfileSuiteLaunchSpec(
            sample=body.sample,
            model_profile_id=body.model_profile_id,
            sut_source_cfg=body.sut_source,
            runtime=body.runtime,
            service_keys=svc_keys,
            allow_local_sut=wb.config.allow_local_sut,
        ),
    )
    response.status_code = status.HTTP_202_ACCEPTED
    return {"mode": "suite", "batch": batch}


@router.get("/reports/{task_id}")
@router.get("/reports/{task_id}/daily_eval_report.{ext}")
def get_task_report_file(request: Request, task_id: str, ext: str = "html") -> Response:
    """Serve a task's generated HTML, JSON, or Markdown report with ETag."""
    if ext not in REPORT_EXT_MIME:
        raise FileNotFoundError("报告文件不存在")
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    target = safe_resolve_under(folder / "run", f"daily_eval_report.{ext}")
    if not target.is_file():
        raise FileNotFoundError("任务尚未生成报告")
    suffix = f"{SUBJECT_REPORT_ETAG}-{task_id}" if ext == "html" else ""
    etag = file_etag(target.stat(), suffix)
    if etag_matches(request.headers.get("If-None-Match"), etag):
        return etag_response(request, b"", REPORT_EXT_MIME[ext], etag=etag)
    data = target.read_bytes()
    if ext == "html":
        data = inject_console_report_meta(
            data,
            task_id=task_id,
            route="task",
            config_href=f"/reports/{task_id}/{CONFIG_FILENAME}",
        )
    return etag_response(request, data, REPORT_EXT_MIME[ext], etag=etag)


@router.get("/reports/{task_id}/daily_eval_config.html")
def get_task_report_config(request: Request, task_id: str) -> Response:
    """Serve the frozen config snapshot HTML for a task report."""
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    return render_report_config_response(request, folder / "run", wb.sut)


@router.get("/comparisons/{base_id}/{head_id}")
def get_task_comparison_html(request: Request, base_id: str, head_id: str) -> Response:
    """Render an HTML side-by-side comparison of two completed tasks."""
    wb = get_workbench(request)
    selected = []
    for tid in (base_id, head_id):
        folder = task_store.task_dir(wb.root, tid)
        task = task_store.read_task(folder)
        if not task["has_report"]:
            raise FileNotFoundError("任务尚未生成报告")
        selected.append((tid, task["config"]["name"], folder / "run"))
    html = render_daily_summary_html(build_task_comparison(selected))
    return Response(content=html.encode("utf-8"), media_type=REPORT_EXT_MIME["html"])


@router.get("/diffs/{base_id}/{head_id}")
@router.get("/diffs/{base_id}/{head_id}/daily_diff.{ext}")
def get_task_diff_view(
    request: Request,
    base_id: str,
    head_id: str,
    ext: str = "html",
    cutoff: str | None = Query(default=None),
) -> Response:
    """Render HTML, JSON, or Markdown diff between two completed tasks."""
    if ext not in REPORT_EXT_MIME:
        raise FileNotFoundError("差异报告格式不支持")
    wb = get_workbench(request)
    dirs = []
    tasks_meta = []
    for role, tid in (("基线任务", base_id), ("对照任务", head_id)):
        folder = task_store.task_dir(wb.root, tid)
        task = task_store.read_task(folder)
        if not task["has_report"]:
            raise FileNotFoundError("任务尚未生成报告")
        dirs.append(folder / "run")
        is_am = (task.get("config") or {}).get("subject_id", "agent_memory") == "agent_memory"
        tasks_meta.append(
            {
                "role": role,
                "id": tid,
                "task_id": tid if is_am else "",
                "name": task["config"]["name"],
                "report_href": f"/reports/{tid}/daily_eval_report.html",
            }
        )
    eff_cutoff = daily_index.resolve_diff_cutoff(dirs[0], dirs[1], cutoff)
    diff_doc = diff_runs(dirs[0], dirs[1], options=DiffOptions(cutoff=eff_cutoff))
    if ext == "json":
        raw = json.dumps(
            sanitize_json_value(diff_doc), ensure_ascii=False, indent=2, allow_nan=False
        )
        return Response(content=raw.encode("utf-8"), media_type=REPORT_EXT_MIME["json"])
    if ext == "md":
        return Response(
            content=render_daily_diff_markdown(diff_doc).encode("utf-8"),
            media_type=REPORT_EXT_MIME["md"],
        )
    html = render_daily_diff_html(
        diff_doc,
        options=DiffHtmlOptions(
            console_tasks=tasks_meta,
            back_href="/#/tasks",
            back_label="任务管理",
            comparison_href=f"/comparisons/{base_id}/{head_id}",
            export_base_href=f"/diffs/{base_id}/{head_id}",
        ),
    )
    return Response(content=html.encode("utf-8"), media_type=REPORT_EXT_MIME["html"])
