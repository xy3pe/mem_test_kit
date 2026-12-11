"""Synchronous daily-worker adapter to the native Agent Memory MCP tool surface."""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

import httpx

from mem_eval.model_access.common_call import current_model_call_context
from mem_eval.sut.harness import SearchExecution, SUTSearchOptions
from mem_eval.sut.observer import snapshot_value

_REQUIRED = {"memory_add", "memory_list", "memory_search"}
_ATTRIBUTION_KEYS = (
    "run_id",
    "sample_attempt",
    "sample_id",
    "query_id",
    "session_id",
    "seed_key",
    "correlation_id",
)


def model_attribution(context: Any) -> dict[str, Any]:
    """Extract only correlation fields that may cross the MCP transport boundary."""
    return {key: getattr(context, key) for key in _ATTRIBUTION_KEYS}


def unpack_result(name: str, result: Any) -> Any:
    """Validate and decode one MCP tool call response."""
    if result.isError:
        message = " ".join(getattr(item, "text", "") for item in result.content)
        raise RuntimeError(f"{name}: {message[:500]}")
    data = result.structuredContent
    # Native dict-returning tools may advertise no outputSchema. FastMCP then
    # serializes their single object as JSON in one TextContent block.
    if data is None:
        if len(result.content) != 1 or result.content[0].type != "text":
            raise ValueError(f"{name} 缺少 JSON 返回")
        data = json.loads(result.content[0].text)
    if name == "memory_add":
        rows = data["result"] if isinstance(data, dict) else data
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not row.get("id") for row in rows
        ):
            raise ValueError("memory_add 返回格式错误")
        return rows
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError(f"{name} 返回格式错误")
    return data


@asynccontextmanager
async def _session(
    url: str, token: str, timeout: float
) -> AsyncIterator[tuple[Any, Any, set[str]]]:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with AsyncExitStack() as stack:
        if url.startswith("stdio://"):
            from mcp.client.stdio import StdioServerParameters, stdio_client

            endpoint = urlsplit(url)
            if endpoint.hostname != "127.0.0.1" or not endpoint.port:
                raise ValueError("stdio 会话需要任务分配的本机服务")
            child = StdioServerParameters(
                command=sys.executable,
                args=["-B", str(Path(__file__).with_name("mcp_stdio.py"))],
                env={"MINI8_STDIO_PORT": str(endpoint.port), "MINI8_STDIO_SECRET": token},
            )
            read, write = await stack.enter_async_context(stdio_client(child))
        else:
            http = await stack.enter_async_context(
                httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=timeout,
                    trust_env=False,
                )
            )
            read, write, _ = await stack.enter_async_context(
                streamable_http_client(url, http_client=http)
            )
        client = await stack.enter_async_context(ClientSession(read, write))
        info = await client.initialize()
        names: set[str] = set()
        cursor: str | None = None
        while True:
            page = await client.list_tools(cursor=cursor)
            names.update(tool.name for tool in page.tools)
            cursor = page.nextCursor
            if not cursor:
                break
        missing = _REQUIRED - names
        if missing:
            raise RuntimeError(f"MCP 服务缺少评测工具 {sorted(missing)}")
        yield client, info, names


class McpAdapter:
    """Synchronous SUT adapter backed by a resident Agent Memory MCP server."""

    def __init__(self, env: Mapping[str, str], telemetry: Callable[[], Any]) -> None:
        self.env = env
        self.telemetry = telemetry
        self.audit = Path(env["LME_CLIENT_API_AUDIT_PATH"]).with_name("mcp-calls.jsonl")
        info = json.loads((Path(env["MINI8_MCP_SERVICE_DIR"]) / "service.json").read_bytes())
        self.classifier = info["classifier"]
        self.component_configuration = info.get("component_configuration", {})
        self.timeout = float(env.get("CANONICAL_JOB_TIMEOUT_SECONDS", 43200))
        self.stack = ExitStack()
        self.portal: Any = None
        self.client: Any = None
        self.seed_key = ""

    def __enter__(self) -> McpAdapter:
        from anyio.from_thread import start_blocking_portal

        try:
            self.portal = self.stack.enter_context(start_blocking_portal())
            connection = _session(
                self.env["MINI8_MCP_URL"],
                self.env["MINI8_MCP_TOKEN"],
                self.timeout,
            )
            self.client, info, names = self.stack.enter_context(
                self.portal.wrap_async_context_manager(connection)
            )
            self.record(
                method="initialize",
                protocol=info.protocolVersion,
                server=info.serverInfo.name,
                tools=sorted(names),
                pid=int(self.env["MINI8_MCP_PID"]),
            )
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *args: object) -> None:
        del args
        self.stack.close()

    def record(self, **fields: Any) -> None:
        with self.audit.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(fields, ensure_ascii=False) + "\n")

    def call(self, name: str, arguments: Mapping[str, Any]) -> Any:
        meta = {
            "daily_bench": {
                "attribution_key": self.env["MINI8_MCP_ATTRIBUTION_KEY"],
                "telemetry": self.telemetry(),
                "model_context": model_attribution(current_model_call_context()),
                "kind": self.env["MINI8_MCP_KIND"],
                "job": self.env["MINI8_MCP_JOB"],
            }
        }
        start = perf_counter()
        try:
            result = self.portal.call(
                partial(
                    self.client.call_tool,
                    name,
                    dict(arguments),
                    read_timeout_seconds=timedelta(seconds=self.timeout),
                    meta=meta,
                )
            )
            payload = unpack_result(name, result)
            count = len(payload if isinstance(payload, list) else payload["items"])
        except Exception:
            self.record(method=name, success=False)
            raise
        self.record(
            method=name,
            success=True,
            count=count,
            seed=self.seed_key,
            elapsed_ms=round((perf_counter() - start) * 1000, 2),
        )
        return payload

    def set_extraction_context(self, sample_id: str, seed_key: str) -> None:
        del sample_id
        self.seed_key = seed_key

    def add(
        self,
        content: str,
        scope: Any,
        *,
        tags: list[str],
        occurred_at: Any,
        metadata: Mapping[str, str],
    ) -> list[_Unit]:
        rows = self.call(
            "memory_add",
            {
                "content": content,
                "scope": snapshot_value(scope),
                "tags": tags,
                "occurred_at": snapshot_value(occurred_at),
                "system_metadata": dict(metadata),
            },
        )
        return [_Unit(row) for row in rows]

    def list_units(self, scope: Any) -> list[_Unit]:
        rows: list[_Unit] = []
        while True:
            page = self.call(
                "memory_list",
                {"scope": snapshot_value(scope), "offset": len(rows), "limit": 100},
            )
            rows.extend(_Unit(row) for row in page["items"])
            if len(rows) == page["count"]:
                return rows
            if not page["items"] or len(rows) > page["count"]:
                raise RuntimeError("MCP memory_list 分页数量不一致")

    def search(
        self,
        query: str,
        context: Any,
        options: SUTSearchOptions,
    ) -> SearchExecution:
        from jiuwen_memory.retrieval.types import RetrievalResult, SchemaTemporalRetrievalResult
        from jiuwen_memory_entry.core.api_contract import _decode

        start = perf_counter()
        payload = self.call(
            "memory_search",
            {
                "query": query,
                "context": snapshot_value(context),
                "filters": options.filters,
                "as_of": snapshot_value(options.as_of),
                "top_k": options.top_k,
                "disclosure": options.disclosure.value,
                "with_trajectory": True,
            },
        )
        result_type = (
            SchemaTemporalRetrievalResult if "schema_temporal" in payload else RetrievalResult
        )
        result = _decode(payload, result_type, path="memory_search")
        wall = (perf_counter() - start) * 1000
        return SearchExecution(result, wall, None, 0, {"trajectory": payload.get("trajectory", [])})

    def provenance(self) -> dict[str, Any]:
        contract_version = (
            "mcp-stdio-v1"
            if self.env["MINI8_MCP_URL"].startswith("stdio://")
            else "mcp-streamable-http-v1"
        )
        return {
            "sut_commit": self.env.get("SUT_COMMIT") or self.env.get("MINI8_SUT_REV"),
            "adapter_contract_version": contract_version,
            "access_mode": "mcp",
            "component_configuration": self.component_configuration,
            "private_boundaries": [],
        }


class _Unit(dict[str, Any]):
    @property
    def id(self) -> Any:
        return self["id"]


__all__ = ["McpAdapter", "model_attribution", "unpack_result"]
