"""Start the pinned SUT's native FastMCP application on a task-owned socket."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import sys
import threading
from pathlib import Path


def main():
    import uvicorn
    from evaluation.sut.harness import component_configuration
    from deepseek_worker import DailyLLMCall, LocalTransport, embedding_adapter, llm_adapter
    from evaluation.model_access.common_call import ModelCallContext, model_call_boundary, model_audit_destination
    from evaluation.model_access.sut_integration import install_evaluation_targets
    from response_transport import telemetry_scope

    sock_fd, config_fd, owner_fd = map(int, sys.argv[1:])
    sys.argv = [sys.argv[0], f"/dev/fd/{config_fd}"]
    install_evaluation_targets()
    llm_adapter.LLMCall = DailyLLMCall
    embedding_adapter.HttpxTransport = LocalTransport
    from jiuwen_memory_entry.mcp_server import __main__ as native

    native._check_binding("127.0.0.1")
    runtime_info = {"pid": os.getpid(), "access_mode": "mcp", "transport": os.environ["MCP_TRANSPORT"],
                    "component_configuration": component_configuration(native._SRV.api),
                    "authentication": os.environ["JIUWEN_MEMORY_MCP_AUTH_MODE"], "engine": type(native._SRV.api._engine).__name__,
                    "classifier": type(getattr(native._SRV.api._engine, "_classifier", None)).__name__}
    (Path(os.environ["MINI8_MCP_SERVICE_DIR"]) / "service.json").write_text(json.dumps(runtime_info))
    invoke = native._invoke_blocking
    jobs_root = Path(os.environ["LME_CLIENT_API_AUDIT_PATH"]).parents[2]

    def observed(verb, payload, *, context=None):
        # MCP request metadata attributes service-side model calls to the canonical job.
        # The native tool still authenticates, authorizes and executes the original request.
        meta = getattr(getattr(context.request_context, "meta", None), "model_extra", None) or {}
        request = meta.get("daily_bench", {})
        supplied = request.get("attribution_key") if isinstance(request, dict) else None
        if not isinstance(supplied, str) or not secrets.compare_digest(supplied.encode(), attribution_key):
            return invoke(verb, payload, context=context)
        kind, job = request.get("kind", ""), request.get("job", "")
        if kind not in ("history_build", "query_eval") or not re.fullmatch("[a-f0-9]{64}", job):
            return invoke(verb, payload, context=context)
        audit = jobs_root / kind / job / "api_audit.jsonl"
        with model_audit_destination(audit), telemetry_scope(**request["telemetry"]), model_call_boundary(
            ModelCallContext(**request["model_context"])
        ):
            return invoke(verb, payload, context=context)

    attribution_key = os.environ["MINI8_MCP_ATTRIBUTION_KEY"].encode()
    native._invoke_blocking = observed
    try:
        native._SRV.restore_dreaming()
        if os.environ["MCP_TRANSPORT"] == "stdio":
            import asyncio
            from evaluation.sut.mcp_stdio import serve
            with socket.socket(fileno=sock_fd) as listener:
                asyncio.run(serve(native, listener, owner_fd, os.environ["AGENT_MEMORY_API_KEY"]))
            return
        server = uvicorn.Server(uvicorn.Config(native.mcp.streamable_http_app(), log_level="warning", access_log=False))
        def watch_owner():
            os.read(owner_fd, 1)
            server.should_exit = True
        threading.Thread(target=watch_owner, daemon=True).start()
        with socket.socket(fileno=sock_fd) as listener:
            server.run(sockets=[listener])
    finally:
        (Path(os.environ["MINI8_MCP_SERVICE_DIR"]) / "connection.json").unlink(missing_ok=True)
        native._SRV.close(wait=True)


if __name__ == "__main__":
    main()
