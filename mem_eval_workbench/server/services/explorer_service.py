"""Memory Explorer service: task catalog, live backend probing, snapshot reads, and MCP proxy."""

from __future__ import annotations

import json
import re
import socket
from collections.abc import Iterator, Mapping
from dataclasses import asdict
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

import httpx

from mem_eval.sut.explorer_backends import BackendError, BackendViews
from mem_eval_workbench.server.services import daily_live, task_store
from mem_eval_workbench.server.services import explorer_daily as ed
from mem_eval_workbench.server.services import explorer_export as ee
from mem_eval_workbench.server.services import explorer_queries as eq
from mem_eval_workbench.server.services import explorer_writes as ew
from mem_eval_workbench.server.services.explorer_builds import resolve_run_dir

TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
READS = frozenset(
    {"list", "get", "search", "questions", "writes", "redis", "elasticsearch", "milvus", "backends"}
)
MCP_READS = READS - {"questions", "writes"}


def _tcp_listening(uri: str) -> bool:
    parsed = urlsplit(uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port
    if port is None:
        return False
    try:
        with socket.create_connection((host, port), timeout=0.35):
            return True
    except OSError:
        return False


def _live_completed(task: Mapping[str, Any], folder: Path) -> Any:
    """Return succeeded query count from the run store for active tasks, else the saved value."""
    if task.get("status") not in {"running", "queued", "stopping"}:
        return task.get("completed")
    query_eval = daily_live.read_job_progress(folder / "run").get("query_eval") or {}
    return int(query_eval.get("succeeded") or 0) if query_eval else task.get("completed")


def task_catalog(root: Path, *, daily_reports: Path | None = None) -> list[dict[str, Any]]:
    """Return all non-draft Agent Memory tasks and daily/weekly runs visible in Explorer."""
    rows: list[dict[str, Any]] = []
    existing_daily: set[tuple[str, str]] = set()
    for path in Path(root).glob("*/task.json"):
        if not TASK_ID_RE.fullmatch(path.parent.name):
            continue
        try:
            task = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(task, dict):
            continue
        cfg = task.get("config") or {}
        if cfg.get("subject_id", "agent_memory") != "agent_memory" or task.get("status") == "draft":
            continue
        batch_id = str(task.get("daily_batch_id") or "")
        if batch_id:
            target_key = str(task.get("daily_target_id") or "").strip()
            if not target_key and task.get("daily_run_dir"):
                target_key = Path(str(task["daily_run_dir"])).name
            if target_key:
                existing_daily.add((batch_id, target_key))
        resolved_src = (
            task["sut_source_resolved"] if isinstance(task.get("sut_source_resolved"), dict) else {}
        )
        cfg_src = cfg["sut_source"] if isinstance(cfg.get("sut_source"), dict) else {}
        rows.append(
            {
                "id": task["id"],
                "name": cfg.get("name", task["id"]),
                "created": task.get("created", ""),
                "started": task.get("started") or "",
                "status": task.get("status", ""),
                "daily_batch_id": batch_id,
                "trigger_source": str(task.get("trigger_source") or ""),
                "routine_plan": str(task.get("routine_plan") or ""),
                "trigger": str(task.get("trigger") or ""),
                "daily_is_sweep": bool(task.get("daily_is_sweep", False)),
                "cutoff": cfg.get("cutoff"),
                "planned": task.get("planned"),
                "completed": _live_completed(task, path.parent),
                "commit": str(resolved_src.get("short_commit") or task.get("sut_revision") or "")[
                    :12
                ],
                "sut_ref": str(resolved_src.get("ref") or cfg_src.get("ref") or ""),
                "backend_mode": cfg.get("backend_mode", "external"),
                "ephemeral_backend_destroyed": bool(task.get("ephemeral_backend_destroyed")),
                "has_report": bool(task.get("has_report"))
                or (path.parent / "run" / "daily_eval_report.json").is_file(),
                "score": task.get("score"),
            }
        )
    rows.extend(ed.daily_catalog_rows(daily_reports, existing_keys=existing_daily))
    return sorted(rows, key=lambda item: (item["created"], item["id"]), reverse=True)


def resolve_task_folder(root: Path, daily_reports: Path | None, task_id: str) -> Path:
    """Resolve an Explorer task ID to a console-task dir or a daily/weekly report target dir."""
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise FileNotFoundError("任务不存在")
    try:
        return task_store.task_dir(root, task_id)
    except FileNotFoundError:
        daily_folder = ed.resolve_daily_folder(daily_reports, task_id)
        if daily_folder is not None:
            return daily_folder
        raise


def resolve_report_task(
    root: Path, *, date: str, run_name: str, daily_reports: Path | None = None
) -> str | None:
    """Resolve an Explorer task ID matching a daily report ``<date>/<run_name>``."""
    if not date or not run_name:
        return None
    rel_suffix = f"{date}/{run_name}"
    suffix = f"/{rel_suffix}"
    candidates: list[tuple[str, str]] = []
    for path in Path(root).glob("*/task.json"):
        if not TASK_ID_RE.fullmatch(path.parent.name):
            continue
        try:
            task = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (task.get("config") or {}).get("subject_id", "agent_memory") != "agent_memory":
            continue
        if task.get("status") == "draft":
            continue
        batch = str(task.get("daily_batch_id") or "")
        run_dir = str(task.get("daily_run_dir") or "").replace("\\", "/").rstrip("/")
        target_id = str(task.get("daily_target_id") or "")
        direct = run_dir == rel_suffix or run_dir.endswith(suffix)
        by_batch = batch == date and target_id == run_name
        if direct or by_batch:
            candidates.append((str(task.get("created") or ""), str(task["id"])))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return ed.resolve_daily_report_id(daily_reports, date=date, run_name=run_name)


def _describe_backends(folder: Path, allocation: Any, backend: BackendViews) -> dict[str, Any]:
    info = backend.describe()
    backend_mode = "external"
    is_ephemeral = False
    task_json = Path(folder) / "task.json"
    if task_json.is_file():
        try:
            t_doc = json.loads(task_json.read_text(encoding="utf-8"))
            backend_mode = str((t_doc.get("config") or {}).get("backend_mode") or "external")
            is_ephemeral = (
                bool(t_doc.get("ephemeral_backend_destroyed")) or backend_mode == "ephemeral-docker"
            )
        except (OSError, ValueError):
            pass
    else:
        backend_mode = "ephemeral-docker"
        is_ephemeral = True
    probes = (
        ("redis", getattr(getattr(allocation, "redis", None), "url_identity", "")),
        (
            "elasticsearch",
            getattr(getattr(allocation, "elasticsearch", None), "endpoint_identity", ""),
        ),
        ("milvus", getattr(getattr(allocation, "milvus", None), "uri_identity", "")),
    )
    offline: list[str] = []
    for name, uri in probes:
        if info.get(name) and uri and not _tcp_listening(uri):
            info[name] = False
            offline.append(name)
    if offline:
        info["backends_offline"] = offline
        if is_ephemeral:
            info["ephemeral_recycled"] = True
    info["backend_mode"] = backend_mode
    live_any = bool(info.get("redis") or info.get("elasticsearch") or info.get("milvus"))
    info["mode"] = "live" if live_any else "snapshot"
    return info


def _search_task_backend(
    backend: BackendViews,
    scope: dict[str, Any],
    fields: Mapping[str, Any],
) -> dict[str, Any]:
    ctx = fields.get("context", {})
    if not isinstance(ctx, dict) or ctx.get("scope") != scope or ctx.get("extensions"):
        raise ValueError("请选择任务的全文检索范围")
    query = fields.get("query")
    top_k = fields.get("top_k", 5)
    invalid_q = not isinstance(query, str) or not query.strip()
    is_int = isinstance(top_k, int) and not isinstance(top_k, bool)
    invalid_k = not is_int or not 1 <= top_k <= 50
    if invalid_q or invalid_k:
        raise ValueError("请输入查询并选择 1 至 50 个结果")
    started = perf_counter()
    found = backend.elasticsearch({"query": query}, search_limit=top_k)
    return {
        "items": found["items"],
        "trajectory": [
            {
                "stage": "全文召回",
                "channel": "Elasticsearch",
                "candidate_count": found["count"],
                "cost_ms": (perf_counter() - started) * 1000,
                "detail": {"index": backend.es_index, "scope": scope},
            }
        ],
    }


def _read_snapshot_operation(
    folder: Path,
    path: Path,
    meta: tuple[str, dict[str, Any], Mapping[str, Any]],
    operation: str,
    fields: dict[str, Any],
) -> dict[str, Any]:
    history_id, scope, build_doc = meta
    if fields.pop("scope", None) != scope:
        raise ValueError("所选范围与任务快照不一致")
    if operation == "writes":
        return ew.writes_list(folder, path, scope, fields, build_doc=build_doc)
    p_stat = path.stat()
    all_units = eq.cached_persisted_units(str(path), p_stat.st_mtime_ns, p_stat.st_size)
    units = [u for u in all_units if u.get("scope") == scope]
    if operation == "questions":
        unit_ids = {str(u.get("id") or "") for u in units if u.get("id")}
        return eq.questions_response(folder, history_id, unit_ids, len(units))
    if operation == "list":
        return eq.record_list(units, fields)
    target_id = fields.get("unit_id")
    for unit in units:
        if unit.get("id") == target_id:
            return unit
    raise FileNotFoundError("未找到记忆记录")


def task_read(
    folder: Path,
    store: str,
    operation: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Execute one read-only Explorer operation on a task's history store."""
    if operation not in READS or not eq.HASH_RE.fullmatch(store):
        raise FileNotFoundError("未找到存储视图")
    path = eq.build_dir(folder) / f"{store}.json"
    if not path.is_file():
        raise FileNotFoundError("未找到历史构建快照")
    history_id, build_doc, allocation = eq.read_build_metadata(path)
    if allocation is None:
        raise FileNotFoundError("此历史尚无存储分配")
    run_meta = json.loads((resolve_run_dir(folder) / "mini8-run.json").read_text(encoding="utf-8"))
    if allocation.run_id != run_meta["run_id"]:
        raise ValueError("存储分配与所选任务不一致")
    fields = dict(payload)
    layer = fields.pop("layer", 2) if operation in {"elasticsearch", "milvus"} else 2
    backend = BackendViews(allocation, layer)
    scope = asdict(allocation.scope)
    if operation == "backends":
        return _describe_backends(folder, allocation, backend)
    if operation in {"redis", "elasticsearch", "milvus"}:
        expected_scope = f"{scope['org']}/{scope['user']}"
        if fields.pop("scope", None) not in (None, expected_scope):
            raise ValueError("所选范围与任务存储不一致")
        return getattr(backend, operation)(fields)
    if operation == "search":
        return _search_task_backend(backend, scope, fields)
    return _read_snapshot_operation(folder, path, (history_id, scope, build_doc), operation, fields)


def mcp_read(
    base: str,
    operation: str,
    body: Mapping[str, Any] | None,
    params: Mapping[str, Any],
    authorization: str | None,
) -> tuple[int, Any]:
    """Proxy a read-only Explorer call to a configured loopback MCP Explorer."""
    if not base or operation not in (MCP_READS | {"logs"}):
        raise FileNotFoundError("未配置本机 MCP Explorer")
    headers = {"Authorization": authorization} if authorization else {}
    try:
        with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
            url = f"{base}/explorer/api/{operation}"
            response = (
                client.get(url, params=dict(params), headers=headers)
                if operation == "logs"
                else client.post(url, json=dict(body or {}), headers=headers)
            )
            if 300 <= response.status_code < 400:
                raise BackendError("MCP Explorer 返回重定向，请检查已配置的服务地址")
            return response.status_code, response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise BackendError("无法读取本机 MCP Explorer") from exc


def export_task_stream(
    root: Path,
    daily_reports: Path | None,
    task_id: str,
    *,
    store_id: str | None = None,
    include_observer: bool = False,
) -> tuple[str, Iterator[bytes]]:
    """Resolve task metadata and build a streaming JSON export for a task or one sample."""
    folder = resolve_task_folder(root, daily_reports, task_id)
    meta = next(
        (row for row in task_catalog(root, daily_reports=daily_reports) if row["id"] == task_id),
        {"id": task_id, "name": folder.name},
    )
    return ee.build_export_stream(
        folder,
        task_id,
        meta,
        store_id=store_id,
        include_observer=include_observer,
    )


store_catalog = eq.store_catalog
task_questions_catalog = eq.task_questions_catalog
log_page = eq.log_page

__all__ = [
    "MCP_READS",
    "READS",
    "export_task_stream",
    "log_page",
    "mcp_read",
    "resolve_report_task",
    "resolve_task_folder",
    "store_catalog",
    "task_catalog",
    "task_questions_catalog",
    "task_read",
]
