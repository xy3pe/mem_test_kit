"""Start the pinned SUT's native FastMCP application on a task-owned socket."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mem_eval.model_access.common_call import (
    ModelCallContext,
    model_audit_destination,
    model_call_boundary,
)
from mem_eval_workbench.daily.response_transport import LocalTransport, telemetry_scope

_HEX64_RE = re.compile(r"[a-f0-9]{64}")


def _build_observed_invoker(
    invoke: Any,
    *,
    jobs_root: Path,
    attribution_key: bytes,
) -> Any:
    def _observed(verb: Any, payload: Any, *, context: Any = None) -> Any:
        req_ctx = getattr(context, "request_context", None)
        meta = getattr(getattr(req_ctx, "meta", None), "model_extra", None) or {}
        request = meta.get("daily_bench", {})
        supplied = request.get("attribution_key") if isinstance(request, dict) else None
        if not isinstance(supplied, str) or not secrets.compare_digest(
            supplied.encode(), attribution_key
        ):
            return invoke(verb, payload, context=context)
        kind = request.get("kind", "")
        job = request.get("job", "")
        if kind not in ("history_build", "query_eval") or not _HEX64_RE.fullmatch(str(job)):
            return invoke(verb, payload, context=context)
        audit = jobs_root / kind / job / "api_audit.jsonl"
        with (
            model_audit_destination(audit),
            telemetry_scope(**request["telemetry"]),
            model_call_boundary(ModelCallContext(**request["model_context"])),
        ):
            return invoke(verb, payload, context=context)

    return _observed


def run_mcp_host(argv: Sequence[str] | None = None) -> int:
    """Launch the native Agent Memory FastMCP server bound to passed file descriptors."""
    import uvicorn

    from mem_eval.model_access import embedding_adapter, llm_adapter
    from mem_eval.model_access.sut_integration import install_evaluation_targets
    from mem_eval.sut.harness import component_configuration
    from mem_eval.sut.mcp_stdio import serve as serve_mcp_stdio
    from mem_eval_workbench.daily.deepseek_worker import DailyLLMCall

    raw_args = list(sys.argv[1:] if argv is None else argv)
    sock_fd, config_fd, owner_fd = (int(item) for item in raw_args[:3])
    sys.argv = [sys.argv[0], f"/dev/fd/{config_fd}"]
    install_evaluation_targets()
    llm_adapter.call_factory = DailyLLMCall
    embedding_adapter.transport_factory = LocalTransport

    from jiuwen_memory_entry.mcp_server import __main__ as native

    native._check_binding("127.0.0.1")  # pylint: disable=protected-access
    srv = native._SRV  # pylint: disable=protected-access
    engine = getattr(srv.api, "_engine", None)
    runtime_info = {
        "pid": os.getpid(),
        "access_mode": "mcp",
        "transport": os.environ["MCP_TRANSPORT"],
        "component_configuration": component_configuration(srv.api),
        "authentication": os.environ["JIUWEN_MEMORY_MCP_AUTH_MODE"],
        "engine": type(engine).__name__,
        "classifier": type(getattr(engine, "_classifier", None)).__name__,
    }
    service_dir = Path(os.environ["MINI8_MCP_SERVICE_DIR"])
    (service_dir / "service.json").write_text(json.dumps(runtime_info), encoding="utf-8")

    jobs_root = Path(os.environ["LME_CLIENT_API_AUDIT_PATH"]).parents[2]
    attribution_key = os.environ["MINI8_MCP_ATTRIBUTION_KEY"].encode()
    native._invoke_blocking = _build_observed_invoker(  # pylint: disable=protected-access
        native._invoke_blocking,  # pylint: disable=protected-access
        jobs_root=jobs_root,
        attribution_key=attribution_key,
    )
    try:
        srv.restore_dreaming()
        if os.environ["MCP_TRANSPORT"] == "stdio":
            with socket.socket(fileno=sock_fd) as listener:
                asyncio.run(
                    serve_mcp_stdio(native, listener, owner_fd, os.environ["AGENT_MEMORY_API_KEY"])
                )
            return 0
        server = uvicorn.Server(
            uvicorn.Config(native.mcp.streamable_http_app(), log_level="warning", access_log=False)
        )

        def _watch_owner() -> None:
            os.read(owner_fd, 1)
            server.should_exit = True

        threading.Thread(target=_watch_owner, daemon=True).start()
        with socket.socket(fileno=sock_fd) as listener:
            server.run(sockets=[listener])
        return 0
    finally:
        (service_dir / "connection.json").unlink(missing_ok=True)
        srv.close(wait=True)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the task-owned FastMCP host subprocess."""
    return run_mcp_host(argv)


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["main", "run_mcp_host"]
