"""Daily evaluation suite routes: runs, live status, trend, summary, and reports."""

from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response, status
from fastapi.responses import RedirectResponse

from mem_eval_workbench.reporting.config_view import CONFIG_FILENAME
from mem_eval_workbench.reporting.diff import (
    DiffHtmlOptions,
    DiffOptions,
    diff_runs,
    render_daily_diff_html,
    render_daily_diff_markdown,
)
from mem_eval_workbench.reporting.summary import build_daily_summary, collect_date_subject_reports
from mem_eval_workbench.reporting.theme import sanitize_json_value
from mem_eval_workbench.reporting.trend import (
    TREND_RENDER_FINGERPRINT,
    build_daily_trend,
    render_daily_trend_html,
    render_daily_trend_markdown,
    write_daily_trend,
)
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
from mem_eval_workbench.server.schemas.daily import (
    DailyRunDeleteRequest,
    DailyRunStartRequest,
    DailyStopRequest,
    ResolveRefRequest,
)
from mem_eval_workbench.server.services import (
    daily_index,
    daily_live,
    daily_suite_builder,
    daily_trigger_service,
    explorer_service,
    routine_plans,
    task_store,
)

router = APIRouter(tags=["daily"])

_PERIOD_TREND_CACHE_MAX = 16
_PERIOD_TREND_CACHE: OrderedDict[tuple[str, str, str], bytes] = OrderedDict()
_PERIOD_TREND_CACHE_LOCK = Lock()


def _period_trend_etag(
    revision: str,
    period: str,
    ext: str,
    *,
    embed: bool,
    commit: str = "",
) -> str:
    mode = "embed" if embed else "full"
    ver = f"{TREND_RENDER_FINGERPRINT}-{commit[:12]}" if commit else TREND_RENDER_FINGERPRINT
    return f'"{revision}-{period}-{mode}-{ext}-{ver}"'


def _render_trend_bytes(
    trend_doc: dict[str, Any],
    ext: str,
    *,
    back_link: tuple[str, str] | None,
) -> bytes:
    if ext == "json":
        raw = json.dumps(
            sanitize_json_value(trend_doc), ensure_ascii=False, indent=2, allow_nan=False
        )
        return raw.encode("utf-8")
    if ext == "md":
        return render_daily_trend_markdown(trend_doc).encode("utf-8")
    return inject_console_report_meta(
        render_daily_trend_html(trend_doc).encode("utf-8"),
        route="trend",
        back_link=back_link,
    )


def _serve_period_trend_file(
    request: Request,
    ext: str,
    period: Literal["daily", "weekly"],
    *,
    embed: bool,
) -> Response:
    wb = get_workbench(request)
    weekly = period == "weekly"
    catalog = daily_index.daily_reports_catalog(
        wb.daily_reports,
        official_only=not weekly,
        weekly_only=weekly,
        task_root=wb.root,
        include_revision=True,
    )
    revision = str(catalog.get("trend_revision") or "")
    commit = str(wb.kit_source.get("commit") or "")
    etag = _period_trend_etag(revision, period, ext, embed=embed, commit=commit)
    if etag_matches(request.headers.get("If-None-Match"), etag):
        return etag_response(request, b"", REPORT_EXT_MIME[ext], etag=etag)
    cache_key = (str(wb.daily_reports.resolve()), str(wb.root.resolve()), etag)
    with _PERIOD_TREND_CACHE_LOCK:
        cached = _PERIOD_TREND_CACHE.get(cache_key)
        if cached is not None:
            _PERIOD_TREND_CACHE.move_to_end(cache_key)
    if cached is None:
        trend_doc = daily_index.period_trend(
            wb.daily_reports,
            wb.root,
            weekly=weekly,
            catalog=catalog,
        )
        trend_back = None if embed else ("/#/daily", "返回工作台")
        cached = _render_trend_bytes(trend_doc, ext, back_link=trend_back)
        with _PERIOD_TREND_CACHE_LOCK:
            _PERIOD_TREND_CACHE[cache_key] = cached
            _PERIOD_TREND_CACHE.move_to_end(cache_key)
            while len(_PERIOD_TREND_CACHE) > _PERIOD_TREND_CACHE_MAX:
                _PERIOD_TREND_CACHE.popitem(last=False)
    return etag_response(request, cached, REPORT_EXT_MIME[ext], etag=etag)


@router.get("/api/daily-reports")
def get_daily_reports_catalog(
    request: Request,
    official_only: bool = Query(default=False),
    revision: bool = False,
    period: Literal["daily", "weekly"] | None = None,
) -> Response:
    """Return catalog of daily report days and runs with ETag."""
    wb = get_workbench(request)
    payload = daily_index.daily_reports_catalog(
        wb.daily_reports,
        official_only=official_only or period == "daily",
        weekly_only=period == "weekly",
        task_root=wb.root,
        include_revision=bool(period and revision),
    )
    raw = json.dumps(sanitize_json_value(payload), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )
    return etag_response(
        request,
        raw,
        "application/json; charset=utf-8",
        etag=bytes_etag(raw),
    )


@router.get("/api/daily/runs/active")
def get_daily_runs_active(request: Request) -> dict[str, Any]:
    """Inspect active daily evaluation suite live status."""
    wb = get_workbench(request)
    defaults = daily_trigger_service.get_trigger_defaults(
        wb.daily_reports,
        wb.kit_root,
        task_root=wb.root,
    )
    return daily_live.get_daily_run_status(
        wb.daily_reports,
        available_targets=defaults["available_targets"],
        defaults_meta={k: v for k, v in defaults.items() if k != "available_targets"},
    )


@router.post("/api/daily/runs/stop")
@router.post("/api/daily/runs/cancel")
def post_daily_runs_stop(request: Request, body: DailyStopRequest) -> dict[str, Any]:
    """Send graceful stop signal to the active daily evaluation suite."""
    wb = get_workbench(request)
    return daily_trigger_service.stop_daily_run(
        wb.daily_reports, body.batch_id, instance_id=body.instance_id
    )


@router.get("/api/daily/runs")
def get_daily_runs(request: Request) -> Response:
    """List all historical and active daily evaluation batches with ETag."""
    wb = get_workbench(request)
    active = get_daily_runs_active(request)
    payload = daily_index.list_daily_runs(wb.daily_reports, active_status=active)
    raw = json.dumps(sanitize_json_value(payload), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )
    return etag_response(
        request,
        raw,
        "application/json; charset=utf-8",
        etag=bytes_etag(raw),
    )


@router.post("/api/daily/runs", status_code=status.HTTP_202_ACCEPTED)
def post_daily_runs_start(request: Request, body: DailyRunStartRequest) -> dict[str, Any]:
    """Start an independent batch or run a saved plan without overrides."""
    wb = get_workbench(request)
    payload = body.model_dump(exclude_none=True, exclude={"routine_plan"})
    if "sampling_preset" in payload:
        raise ValueError("请直接提交选题配置")
    if body.routine_plan:
        if payload:
            raise ValueError("定时任务只能使用已保存的配置，请先保存修改")
        payload = routine_plans.manual_run_payload(
            wb.daily_reports,
            body.routine_plan,
            available_targets=daily_suite_builder.available_daily_targets(
                wb.kit_root, task_root=wb.root
            ),
        )
    return daily_trigger_service.start_daily_run(
        wb.daily_reports,
        payload,
        daily_trigger_service.DailyRunLaunchContext(
            bench=wb.bench,
            kit=wb.kit_root,
            sut=wb.sut,
            triggered_by=remote_user(request) or "console",
            routine_plan=body.routine_plan,
            kit_source=wb.kit_source,
            credential=wb.credential,
        ),
    )


@router.get("/api/daily/runs/{batch_id}")
def get_daily_run_detail(request: Request, batch_id: str) -> dict[str, Any]:
    """Inspect target-level progress and reports for one daily batch."""
    wb = get_workbench(request)
    active = daily_live.get_daily_run_status(wb.daily_reports)
    return daily_index.get_daily_run_detail(wb.daily_reports, batch_id, active_status=active)


@router.delete("/api/daily/runs/{batch_id}")
@router.post("/api/daily/runs/{batch_id}/delete")
def delete_daily_run(
    request: Request,
    batch_id: str,
    body: DailyRunDeleteRequest | None = None,
) -> dict[str, Any]:
    """Delete a completed daily evaluation batch and refresh trend artifacts."""
    wb = get_workbench(request)
    confirm = body.confirm_batch_id.strip() if body else ""

    def _refresh_trend(root_path: Path) -> None:
        if daily_index.daily_reports_catalog(root_path)["days"]:
            write_daily_trend(build_daily_trend(root_path), root_path)

    return daily_trigger_service.delete_daily_batch(
        wb.daily_reports,
        batch_id,
        confirm_batch_id=confirm,
        task_root=wb.root,
        on_trend_invalidate=_refresh_trend,
    )


@router.get("/api/daily/trigger-defaults")
def get_daily_trigger_defaults(request: Request) -> dict[str, Any]:
    """Return available targets and default SUT source for daily triggers."""
    wb = get_workbench(request)
    return daily_trigger_service.get_trigger_defaults(
        wb.daily_reports,
        wb.kit_root,
        task_root=wb.root,
    )


@router.post("/api/daily/resolve-ref")
def post_daily_resolve_ref(request: Request, body: ResolveRefRequest) -> dict[str, Any]:
    """Validate and preview a SUT git branch, commit, or MR reference."""
    wb = get_workbench(request)
    return daily_trigger_service.resolve_ref_preview(
        wb.bench,
        body.model_dump(exclude_none=True),
        allow_local=wb.config.allow_local_sut,
    )


@router.get("/api/daily/trend")
def get_daily_trend_json(
    request: Request, period: Literal["daily", "weekly"] | None = None
) -> dict[str, Any]:
    """Build and return cross-day trend JSON."""
    wb = get_workbench(request)
    if period:
        trend = daily_index.period_trend(wb.daily_reports, wb.root, weekly=period == "weekly")
        return sanitize_json_value(trend)
    return sanitize_json_value(build_daily_trend(wb.daily_reports))


@router.get("/api/daily/summary/{batch_id}")
def get_daily_summary_json(request: Request, batch_id: str) -> dict[str, Any]:
    """Return daily summary JSON for ``batch_id``."""
    wb = get_workbench(request)
    day_dir = safe_resolve_under(wb.daily_reports, batch_id)
    if not day_dir.is_dir():
        raise FileNotFoundError("日评批次不存在")
    summary_file = day_dir / "daily-summary.json"
    if summary_file.is_file():
        return json.loads(summary_file.read_text(encoding="utf-8"))
    loaded, _errors = collect_date_subject_reports(day_dir)
    if not loaded:
        raise FileNotFoundError("该批次暂无汇总数据")
    return sanitize_json_value(build_daily_summary(day_dir, run_date=batch_id))


@router.get("/api/daily/diff")
def get_daily_diff_json(
    request: Request,
    base: str = Query(default=""),
    head: str = Query(default=""),
    cutoff: str | None = Query(default=None),
) -> dict[str, Any]:
    """Compute JSON diff between two ``<date>/<run_name>`` daily reports."""
    base_parts = [p for p in base.strip().split("/") if p]
    head_parts = [p for p in head.strip().split("/") if p]
    if len(base_parts) != 2 or len(head_parts) != 2:
        raise ValueError("base 与 head 必须为 <date>/<run_name> 格式")
    wb = get_workbench(request)
    dir_a = safe_resolve_under(wb.daily_reports, base_parts[0], base_parts[1])
    dir_b = safe_resolve_under(wb.daily_reports, head_parts[0], head_parts[1])
    eff_cutoff = daily_index.resolve_diff_cutoff(dir_a, dir_b, cutoff)
    return sanitize_json_value(diff_runs(dir_a, dir_b, options=DiffOptions(cutoff=eff_cutoff)))


@router.get("/daily-reports")
@router.get("/daily-reports/")
def redirect_daily_reports() -> RedirectResponse:
    """Redirect bare /daily-reports to the frontend SPA daily overview."""
    return RedirectResponse(url="/#/daily", status_code=status.HTTP_302_FOUND)


@router.get("/daily-reports/daily-trend.{ext}")
def get_daily_trend_file(
    request: Request, ext: str, period: Literal["daily", "weekly"] | None = None
) -> Response:
    """Serve daily-trend.{html,json,md}, building on demand when missing."""
    if ext not in REPORT_EXT_MIME:
        raise FileNotFoundError("趋势报告格式不支持")
    embed = request.query_params.get("embed") == "1"
    if period:
        return _serve_period_trend_file(request, ext, period, embed=embed)
    wb = get_workbench(request)
    target = safe_resolve_under(wb.daily_reports, f"daily-trend.{ext}")
    trend_back = None if embed else ("/#/daily", "返回工作台")
    if target.is_file():
        data = target.read_bytes()
        if ext == "html":
            data = inject_console_report_meta(data, route="trend", back_link=trend_back)
        return etag_response(
            request,
            data,
            REPORT_EXT_MIME[ext],
            etag=file_etag(target.stat(), "trend-embed" if embed else "trend-v2"),
            cache_control="private, max-age=15, must-revalidate",
        )
    if not daily_index.daily_reports_catalog(wb.daily_reports)["days"]:
        raise FileNotFoundError("跨天趋势看板尚未生成")
    trend_doc = build_daily_trend(wb.daily_reports)
    return Response(
        content=_render_trend_bytes(trend_doc, ext, back_link=trend_back),
        media_type=REPORT_EXT_MIME[ext],
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.get("/daily-reports/{batch_id}")
@router.get("/daily-reports/{batch_id}/")
def redirect_daily_batch(batch_id: str) -> RedirectResponse:
    """Redirect /daily-reports/<batch_id> to the SPA suite detail view."""
    if not daily_index.DATE_DIR_RE.fullmatch(batch_id):
        raise FileNotFoundError("日评批次不存在")
    return RedirectResponse(url=f"/#/suite/{batch_id}", status_code=status.HTTP_302_FOUND)


@router.get("/daily-reports/{batch_id}/daily-suite-index.md")
def get_daily_suite_index(request: Request, batch_id: str) -> Response:
    """Serve batch daily-suite-index.md."""
    wb = get_workbench(request)
    target = safe_resolve_under(wb.daily_reports, batch_id, "daily-suite-index.md")
    if not target.is_file():
        raise FileNotFoundError("批次索引不存在")
    return Response(content=target.read_bytes(), media_type=REPORT_EXT_MIME["md"])


@router.get("/daily-reports/{batch_id}/daily-summary.{ext}")
def get_daily_summary_file(request: Request, batch_id: str, ext: str) -> Response:
    """Serve batch daily-summary.{html,json,md}."""
    if ext not in REPORT_EXT_MIME:
        raise FileNotFoundError("汇总报告格式不支持")
    wb = get_workbench(request)
    target = safe_resolve_under(wb.daily_reports, batch_id, f"daily-summary.{ext}")
    if not target.is_file():
        raise FileNotFoundError("当日汇总报告不存在")
    data = target.read_bytes()
    if ext == "html":
        suite_href = f"/#/suite/{quote(batch_id, safe='')}"
        data = inject_console_report_meta(
            data, route="summary", back_link=(suite_href, "返回批次详情")
        )
    return Response(content=data, media_type=REPORT_EXT_MIME[ext])


@router.get("/daily-reports/{batch_id}/{run_name}/daily_eval_config.html")
def get_daily_report_config(request: Request, batch_id: str, run_name: str) -> Response:
    """Serve frozen config snapshot HTML for a daily target report."""
    wb = get_workbench(request)
    run_dir = safe_resolve_under(wb.daily_reports, batch_id, run_name)
    return render_report_config_response(request, run_dir, wb.sut)


@router.get("/daily-reports/{batch_id}/{run_name}/daily_eval_report.{ext}")
def get_daily_report_file(
    request: Request,
    batch_id: str,
    run_name: str,
    ext: str,
) -> Response:
    """Serve a daily target's HTML, JSON, or Markdown report with ETag."""
    if ext not in REPORT_EXT_MIME:
        raise FileNotFoundError("日评报告格式不支持")
    wb = get_workbench(request)
    target = safe_resolve_under(wb.daily_reports, batch_id, run_name, f"daily_eval_report.{ext}")
    if not target.is_file():
        raise FileNotFoundError("日评报告不存在")
    tid = (
        explorer_service.resolve_report_task(wb.root, date=batch_id, run_name=run_name)
        if ext == "html"
        else ""
    )
    suffix = f"{SUBJECT_REPORT_ETAG}-{tid or ''}" if ext == "html" else ""
    etag = file_etag(target.stat(), suffix)
    data = target.read_bytes()
    if ext == "html":
        suite_href = f"/#/suite/{quote(batch_id, safe='')}"
        data = inject_console_report_meta(
            data,
            task_id=tid or "",
            route="daily",
            config_href=f"/daily-reports/{batch_id}/{run_name}/{CONFIG_FILENAME}",
            back_link=(suite_href, "返回批次详情"),
        )
    return etag_response(request, data, REPORT_EXT_MIME[ext], etag=etag)


@router.get("/daily-diffs/{d_a}/{r_a}/{d_b}/{r_b}")
@router.get("/daily-diffs/{d_a}/{r_a}/{d_b}/{r_b}/daily_diff.{ext}")
def get_daily_diff_view(request: Request, ext: str = "html") -> Response:
    """Render HTML/JSON/MD diff between two daily reports."""
    if ext not in REPORT_EXT_MIME:
        raise FileNotFoundError("差异报告格式不支持")
    params = request.path_params
    d_a, r_a, d_b, r_b = params["d_a"], params["r_a"], params["d_b"], params["r_b"]
    cutoff = request.query_params.get("cutoff")
    wb = get_workbench(request)
    dir_a = safe_resolve_under(wb.daily_reports, d_a, r_a)
    dir_b = safe_resolve_under(wb.daily_reports, d_b, r_b)
    has_a = (dir_a / "daily_eval_report.json").is_file()
    has_b = (dir_b / "daily_eval_report.json").is_file()
    if not has_a or not has_b:
        raise FileNotFoundError("日评报告不存在")
    eff_cutoff = daily_index.resolve_diff_cutoff(dir_a, dir_b, cutoff)
    diff_doc = diff_runs(dir_a, dir_b, options=DiffOptions(cutoff=eff_cutoff))
    if ext == "json":
        raw = json.dumps(
            sanitize_json_value(diff_doc),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        return Response(content=raw.encode("utf-8"), media_type=REPORT_EXT_MIME["json"])
    if ext == "md":
        return Response(
            content=render_daily_diff_markdown(diff_doc).encode("utf-8"),
            media_type=REPORT_EXT_MIME["md"],
        )
    tid_a = explorer_service.resolve_report_task(wb.root, date=d_a, run_name=r_a) or ""
    tid_b = explorer_service.resolve_report_task(wb.root, date=d_b, run_name=r_b) or ""
    html = render_daily_diff_html(
        diff_doc,
        options=DiffHtmlOptions(
            console_tasks=[
                {
                    "role": "基线日评",
                    "id": f"{d_a}/{r_a}",
                    "task_id": tid_a,
                    "name": diff_doc["base"]["label"],
                    "report_href": f"/daily-reports/{d_a}/{r_a}/daily_eval_report.html",
                },
                {
                    "role": "对照日评",
                    "id": f"{d_b}/{r_b}",
                    "task_id": tid_b,
                    "name": diff_doc["head"]["label"],
                    "report_href": f"/daily-reports/{d_b}/{r_b}/daily_eval_report.html",
                },
            ],
            back_href="/#/daily",
            back_label="评测趋势",
            export_base_href=f"/daily-diffs/{d_a}/{r_a}/{d_b}/{r_b}",
        ),
    )
    return Response(content=html.encode("utf-8"), media_type=REPORT_EXT_MIME["html"])


@router.get("/task-vs-daily-diff/{task_id}/{d_date}/{d_run}")
@router.get("/task-vs-daily-diff/{task_id}/{d_date}/{d_run}/daily_diff.{ext}")
def get_task_vs_daily_diff(request: Request, ext: str = "html") -> Response:
    """Render HTML/JSON/MD diff between a console task and a daily report."""
    if ext not in REPORT_EXT_MIME:
        raise FileNotFoundError("差异报告格式不支持")
    params = request.path_params
    task_id, d_date, d_run = params["task_id"], params["d_date"], params["d_run"]
    base = request.query_params.get("base", "")
    cutoff = request.query_params.get("cutoff")
    wb = get_workbench(request)
    folder = task_store.task_dir(wb.root, task_id)
    task = task_store.read_task(folder)
    if not task["has_report"]:
        raise FileNotFoundError("任务尚未生成报告")
    daily_dir = safe_resolve_under(wb.daily_reports, d_date, d_run)
    if not (daily_dir / "daily_eval_report.json").is_file():
        raise FileNotFoundError("日评报告不存在")
    task_is_base = base.strip().lower() == "task"
    left_dir, right_dir = (
        (folder / "run", daily_dir) if task_is_base else (daily_dir, folder / "run")
    )
    eff_cutoff = daily_index.resolve_diff_cutoff(left_dir, right_dir, cutoff)
    diff_doc = diff_runs(left_dir, right_dir, options=DiffOptions(cutoff=eff_cutoff))
    if ext == "json":
        raw = json.dumps(
            sanitize_json_value(diff_doc),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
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
            back_href=f"/#/task/{task_id}",
            back_label="任务详情",
            export_base_href=f"/task-vs-daily-diff/{task_id}/{d_date}/{d_run}",
        ),
    )
    return Response(content=html.encode("utf-8"), media_type=REPORT_EXT_MIME["html"])
