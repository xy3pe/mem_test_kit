"""Shared runtime state container and ETag/report response helpers for routers."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Request, Response

from mem_eval_workbench.reporting.config_view import CONFIG_FILENAME, render_report_config
from mem_eval_workbench.reporting.theme import DAILY_QUESTION_LAYOUT
from mem_eval_workbench.server.config import WorkbenchConfig
from mem_eval_workbench.server.middleware import (
    bytes_etag,
    etag_matches,
    extract_remote_user,
    safe_resolve_under,
)

REPORT_EXT_MIME: dict[str, str] = {
    "html": "text/html; charset=utf-8",
    "md": "text/plain; charset=utf-8",
    "json": "application/json; charset=utf-8",
}
_REPORT_LAYOUT = DAILY_QUESTION_LAYOUT.encode("utf-8")
_ARCHIVED_LAYOUT = re.compile(
    rb'<style id="daily-question-layout">.*?</style>\s*<script>.*?</script>',
    re.DOTALL,
)
SUBJECT_REPORT_ETAG = "config-link-v1-" + hashlib.sha256(_REPORT_LAYOUT).hexdigest()[:12]


@dataclass
class WorkbenchState:
    """Resolved runtime state attached to ``app.state.workbench``."""

    config: WorkbenchConfig
    bench: Path
    sut: Path
    root: Path
    daily_reports: Path
    kit_root: Path
    frontend_dir: Path
    revision: str
    tags: list[str]
    credential: str
    explorer_mcp: str


def get_workbench(request: Request) -> WorkbenchState:
    """Return the active ``WorkbenchState`` from FastAPI ``app.state``."""
    return request.app.state.workbench


def remote_user(request: Request) -> str:
    """Return trusted X-Remote-User for this request (empty unless public_origin set)."""
    wb = get_workbench(request)
    return extract_remote_user(request, wb.config)


def etag_response(
    request: Request,
    data: bytes,
    media_type: str,
    *,
    etag: str,
    cache_control: str = "private, no-cache",
) -> Response:
    """Return 304 Not Modified when ETag matches, otherwise 200 with ETag header."""
    if etag_matches(request.headers.get("If-None-Match"), etag):
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": cache_control, "Vary": "Accept-Encoding"},
        )
    return Response(
        content=data,
        status_code=200,
        media_type=media_type,
        headers={"ETag": etag, "Cache-Control": cache_control, "Vary": "Accept-Encoding"},
    )


def inject_console_report_meta(
    raw: bytes,
    *,
    task_id: str = "",
    route: str = "daily",
    config_href: str = "",
) -> bytes:
    """Inject console-only <meta> tags and updated layout CSS into served HTML reports."""
    tags = ['<meta name="mem-eval-workbench" content="1">']
    if route:
        tags.append(f'<meta name="mem-eval-console-route" content="{route}">')
    if task_id and re.fullmatch(r"[a-f0-9]{32}", task_id):
        tags.append(f'<meta name="mem-eval-console-task" content="{task_id}">')
    if config_href:
        if b'id="q-detail-table"' in raw and _REPORT_LAYOUT not in raw:
            head, end, body = raw.partition(b"</head>")
            if end:
                head = _ARCHIVED_LAYOUT.sub(b"", head, count=1)
                raw = head + _REPORT_LAYOUT + b"\n" + end + body
        relative_href = f'href="{CONFIG_FILENAME}"'.encode()
        if relative_href in raw:
            raw = raw.replace(relative_href, f'href="{config_href}"'.encode())
    inject = ("\n" + "\n".join(tags)).encode("utf-8")
    idx = raw.find(b"<head>")
    if idx != -1:
        pos = idx + len(b"<head>")
        return raw[:pos] + inject + raw[pos:]
    return raw


def render_report_config_response(request: Request, run_dir: Path, sut: Path) -> Response:
    """Serve ``daily_eval_config.html`` rendered from ``daily_eval_report.json`` or static file."""
    source = safe_resolve_under(run_dir, "daily_eval_report.json")
    if source.is_file():
        report = json.loads(source.read_bytes())
        has_subj = isinstance(report, dict) and isinstance(report.get("1_test_subject"), dict)
        has_group = (
            bool((report.get("2_config_group") or {}).get("config_group")) if has_subj else False
        )
        if not has_group:
            raise FileNotFoundError("该报告缺少配置快照")
        data = render_report_config(report, run_dir, sut=str(sut)).encode("utf-8")
    else:
        data = safe_resolve_under(run_dir, CONFIG_FILENAME).read_bytes()
    return etag_response(request, data, REPORT_EXT_MIME["html"], etag=bytes_etag(data))


def json_payload_response(payload: Any, *, status_code: int = 200) -> Response:
    """Serialize payload as UTF-8 JSON bytes response."""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return Response(
        content=raw, status_code=status_code, media_type="application/json; charset=utf-8"
    )
