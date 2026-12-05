"""Bind the local Explorer to an evaluation task and its recorded storage allocation."""

import json
import os
import re
import socket
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import httpx

from . import daily_console as tasks
from .memory_store_lifecycle import allocation_from_mapping
from ..sut.explorer_backends import BackendError, BackendViews


HASH = re.compile(r"[a-f0-9]{64}")
READS = {"list", "get", "search", "redis", "elasticsearch", "milvus", "backends"}
LOG_BYTES = 64 * 1024


def task_catalog(root):
    rows = []
    for path in root.glob("*/task.json"):
        if not tasks.ID.fullmatch(path.parent.name):
            continue
        task = tasks.read_json(path)
        if task["config"].get("subject_id", "agent_memory") == "agent_memory" and task["status"] != "draft":
            rows.append({"id": task["id"], "name": task["config"]["name"], "created": task["created"]})
    return sorted(rows, key=lambda t: (t["created"], t["id"]), reverse=True)


def _build_dir(folder):
    return folder / "run/artifacts/canonical/history-builds"


_HEAD_HISTORY_RE = re.compile(r'"history_id"\s*:\s*("(?:\\.|[^"\\])*")')
_HEAD_SAMPLE_RE = re.compile(r'"sample_id"\s*:\s*(-?\d+)')


def _fast_extract_store_metadata(path):
    """Extract (history_id, sample_id, allocation) from head/tail slices without parsing multi-MB persisted_units."""
    size = path.stat().st_size
    if size <= 65536:
        build = tasks.read_json(path)
        allocation = build.get("allocation")
        return build["history_id"], build["sample_id"], allocation_from_mapping(allocation) if allocation else None
    with path.open("rb") as handle:
        head = handle.read(4096).decode("utf-8", errors="ignore")
        tail_len = min(size, 32768)
        handle.seek(size - tail_len)
        tail = handle.read(tail_len).decode("utf-8", errors="ignore")
    hm = _HEAD_HISTORY_RE.search(head)
    sm = _HEAD_SAMPLE_RE.search(head)
    alloc_idx = tail.rfind('"allocation"')
    if hm and sm and alloc_idx != -1:
        brace_idx = tail.find("{", alloc_idx)
        null_idx = tail.find("null", alloc_idx)
        if null_idx != -1 and (brace_idx == -1 or null_idx < brace_idx):
            return json.loads(hm.group(1)), int(sm.group(1)), None
        if brace_idx != -1:
            try:
                allocation, _ = json.JSONDecoder().raw_decode(tail, brace_idx)
                if isinstance(allocation, dict):
                    return json.loads(hm.group(1)), int(sm.group(1)), allocation_from_mapping(allocation)
            except ValueError:
                pass
    build = tasks.read_json(path)
    allocation = build.get("allocation")
    return build["history_id"], build["sample_id"], allocation_from_mapping(allocation) if allocation else None


@lru_cache(maxsize=2048)
def _store_metadata(path, mtime_ns, size):
    # Keep only the locator and menu fields, never a full conversation in this cache.
    return _fast_extract_store_metadata(path)


def _tcp_listening(uri: str) -> bool:
    if not uri:
        return False
    parsed = urlsplit(uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port
    if not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=0.08):
            return True
    except OSError:
        return False


def _metadata(path):
    stat = path.stat()
    return _store_metadata(path, stat.st_mtime_ns, stat.st_size)


def store_catalog(folder):
    stores = []
    for path in _build_dir(folder).glob("*.json"):
        if HASH.fullmatch(path.stem):
            try:
                history, sample, allocation = _metadata(path)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if allocation:
                stores.append({"id": path.stem, "name": history, "sample": sample})
    return sorted(stores, key=lambda s: (s["sample"], s["name"]))


@lru_cache(maxsize=16)
def _cached_persisted_units(path_str: str, mtime_ns: int, size: int) -> tuple[dict, ...]:
    del mtime_ns, size
    doc = tasks.read_json(Path(path_str))
    raw = doc.get("persisted_units")
    return tuple(raw) if isinstance(raw, list) else ()


def _trim_incomplete_utf8_tail(data: bytes) -> bytes:
    """Drop an incomplete trailing UTF-8 multibyte sequence (at most 3 bytes)."""
    if not data:
        return data
    n = len(data)
    # Walk back up to 3 continuation bytes (0b10xxxxxx) to find a leading byte.
    i = n - 1
    while i >= max(0, n - 4) and (data[i] & 0xC0) == 0x80:
        i -= 1
    if i < 0:
        return data
    lead = data[i]
    if lead < 0x80:
        return data
    if (lead & 0xE0) == 0xC0:
        expected = 2
    elif (lead & 0xF0) == 0xE0:
        expected = 3
    elif (lead & 0xF8) == 0xF0:
        expected = 4
    else:
        return data
    if n - i < expected:
        return data[:i]
    return data


def _record_list(units, payload):
    offset, limit = payload.get("offset", 0), payload.get("limit", 20)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("分页参数无效")
    rule = payload.get("filters")
    if rule is not None:
        if not isinstance(rule, dict) or rule.get("field") != "tier" or rule.get("op") != "eq":
            raise ValueError("仅支持按记忆层级过滤")
        units = [u for u in units if u.get("tier") == rule.get("value")]
    return {"count": len(units), "items": units[offset:offset + limit]}


def task_read(folder, store, operation, payload):
    if operation not in READS or not HASH.fullmatch(store):
        raise FileNotFoundError("未找到存储视图")
    path = _build_dir(folder) / (store + ".json")
    _, _, allocation = _metadata(path)
    if allocation is None:
        raise FileNotFoundError("此历史尚无存储分配")
    if allocation.run_id != tasks.read_json(folder / "run/mini8-run.json")["run_id"]:
        raise ValueError("存储分配与所选任务不一致")
    fields = dict(payload)
    layer = fields.pop("layer", 2) if operation in {"elasticsearch", "milvus"} else 2
    backend = BackendViews(allocation, layer)
    scope = asdict(allocation.scope)
    if operation == "backends":
        info = backend.describe()
        is_ephemeral = False
        try:
            t_doc = tasks.read_json(folder / "task.json")
            is_ephemeral = (
                bool(t_doc.get("ephemeral_backend_destroyed"))
                or (t_doc.get("config") or {}).get("backend_mode") == "ephemeral-docker"
            )
        except (OSError, ValueError):
            is_ephemeral = False
        redis_uri = getattr(getattr(allocation, "redis", None), "url_identity", "")
        es_uri = getattr(getattr(allocation, "elasticsearch", None), "endpoint_identity", "")
        milvus_uri = getattr(getattr(allocation, "milvus", None), "uri_identity", "")
        offline = []
        if info.get("redis") and redis_uri and not _tcp_listening(redis_uri):
            info["redis"] = False
            offline.append("redis")
        if info.get("elasticsearch") and es_uri and not _tcp_listening(es_uri):
            info["elasticsearch"] = False
            offline.append("elasticsearch")
        if info.get("milvus") and milvus_uri and not _tcp_listening(milvus_uri):
            info["milvus"] = False
            offline.append("milvus")
        if offline:
            info["backends_offline"] = offline
            if is_ephemeral:
                info["ephemeral_recycled"] = True
        return info
    if operation in {"redis", "elasticsearch", "milvus"}:
        if fields.pop("scope", None) not in (None, scope["org"] + "/" + scope["user"]):
            raise ValueError("所选范围与任务存储不一致")
        return getattr(backend, operation)(fields)
    if operation == "search":
        ctx = fields.get("context", {})
        if not isinstance(ctx, dict) or ctx.get("scope") != scope or ctx.get("extensions"):
            raise ValueError("请选择任务的全文检索范围")
        query, top_k = fields.get("query"), fields.get("top_k", 5)
        if not isinstance(query, str) or not query.strip() or type(top_k) is not int or not 1 <= top_k <= 50:
            raise ValueError("请输入查询并选择 1 至 50 个结果")
        started = perf_counter()
        found = backend.elasticsearch({"query": query}, search_limit=top_k)
        return {"items": found["items"], "trajectory": [{
            "stage": "全文召回", "channel": "Elasticsearch", "candidate_count": found["count"],
            "cost_ms": (perf_counter() - started) * 1000, "detail": {"index": backend.es_index, "scope": scope},
        }]}
    if fields.pop("scope", None) != scope:
        raise ValueError("所选范围与任务快照不一致")
    p_stat = path.stat()
    all_units = _cached_persisted_units(str(path), p_stat.st_mtime_ns, p_stat.st_size)
    units = [u for u in all_units if u.get("scope") == scope]
    if operation == "list":
        return _record_list(units, fields)
    for unit in units:
        if unit.get("id") == fields.get("unit_id"):
            return unit
    raise FileNotFoundError("未找到记忆记录")


def log_page(folder, params):
    if set(params) - {"before", "after", "file"} or ("before" in params and "after" in params):
        raise ValueError("日志游标无效")
    before, after = (int(params[k]) if k in params else None for k in ("before", "after"))
    if any(v is not None and v < 0 for v in (before, after)):
        raise ValueError("日志游标超出范围")
    task_active = True
    try:
        t_doc = tasks.read_json(folder / "task.json")
        task_active = t_doc.get("status") in {"running", "queued"}
    except (OSError, ValueError):
        task_active = False
    with (folder / "execution.log").open("rb") as stream:
        stat = os.fstat(stream.fileno())
        size, file_id = stat.st_size, f"{stat.st_dev}:{stat.st_ino}"
        if params.get("file") != file_id:
            before = after = None
        if after is not None and after <= size:
            start, end = after, min(after + LOG_BYTES, size)
        else:
            end = min(size, before) if before is not None else size
            start = max(0, end - LOG_BYTES)
        def boundary(offset):
            if offset < size:
                for _ in range(3):
                    stream.seek(offset)
                    byte = stream.read(1)
                    if not offset or not byte or byte[0] & 0xC0 != 0x80:
                        break
                    offset -= 1
            return offset
        start, end = boundary(start), boundary(end)
        stream.seek(start)
        data = stream.read(end - start)
        if end == size and task_active:
            data = _trim_incomplete_utf8_tail(data)
    return {"start": start, "end": start + len(data), "text": data.decode("utf8", errors="replace"),
            "size": size, "file_id": file_id, "task_active": task_active}


def mcp_read(base, operation, body, params, authorization):
    if not base or operation not in READS | {"logs"}:
        raise FileNotFoundError("未配置本机 MCP Explorer")
    headers = {"Authorization": authorization} if authorization else {}
    try:
        with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
            url = f"{base}/explorer/api/{operation}"
            response = (client.get(url, params=params, headers=headers) if operation == "logs"
                        else client.post(url, json=body, headers=headers))
            if 300 <= response.status_code < 400:
                raise BackendError("MCP Explorer 返回重定向，请检查已配置的服务地址")
            return response.status_code, response.json()
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        raise BackendError("无法读取本机 MCP Explorer") from exc
