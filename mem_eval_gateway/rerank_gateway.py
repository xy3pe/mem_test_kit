"""Rerank Gateway process: transparent forwarding with JSON-input rate metering."""

from __future__ import annotations

import argparse
import json
import logging
import math
import signal
import sys
from typing import Any

from .config import ConfigError, load_embedding_config, load_gateway_manifest
from .embedding_gateway import EmbeddingGatewayRuntime
from .runtime import GatewayHTTPServer, GatewayRequestHandler, GatewayRuntimeSettings
from .shared import GatewayError

LOGGER = logging.getLogger(__name__)


class RerankGatewayRuntime(EmbeddingGatewayRuntime):
    """Rerank-specific Gateway runtime reusing embedding rate/auth lifecycle."""

    provider = "rerank"
    business_path = "/v1/rerank"


def estimate_rerank_tokens(body: bytes) -> int:
    """Estimate UTF-8 token load from a rerank request's query and documents."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_rerank_request",
            "rerank request body must be a JSON object",
        ) from exc
    if not isinstance(payload, dict):
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_rerank_request",
            "rerank request body must be a JSON object",
        )
    query = payload.get("query")
    documents = payload.get("documents")
    if not isinstance(query, str) or not query.strip():
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_rerank_query",
            "query must be a non-empty string",
        )
    if (
        not isinstance(documents, list)
        or not documents
        or any(not isinstance(item, str) for item in documents)
    ):
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_rerank_documents",
            "documents must be a non-empty string array",
        )
    text = [query, *documents]
    return max(1, math.ceil(sum(len(item.encode("utf-8")) for item in text) / 3))


class RerankGatewayHandler(GatewayRequestHandler):
    """HTTP handler serving /v1/rerank with local token estimation."""

    @property
    def business_path(self) -> str:
        """Return rerank route."""
        return "/v1/rerank"

    def estimate_tokens(self, body: bytes) -> int:
        """Estimate token usage from query and documents prior to forwarding."""
        _ = self
        return estimate_rerank_tokens(body)


def create_server(
    runtime: RerankGatewayRuntime,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> GatewayHTTPServer:
    """Create a GatewayHTTPServer bound to a RerankGatewayRuntime."""
    server = GatewayHTTPServer((host, int(port)), RerankGatewayHandler)
    server.runtime = runtime
    return server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--upstream-url", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--audit-jsonl", required=True)
    parser.add_argument("--default-timeout-seconds", type=float, default=300.0)
    return parser


def _run(args: argparse.Namespace) -> int:
    providers = load_gateway_manifest(args.manifest)
    provider = providers["rerank"]
    runtime = RerankGatewayRuntime(
        GatewayRuntimeSettings(
            upstream_url=args.upstream_url,
            local_tokens=list(provider.local_tokens),
            config_path=args.config,
            state_file=args.state_file,
            audit_jsonl=args.audit_jsonl,
            loader=load_embedding_config,
            default_timeout_seconds=args.default_timeout_seconds,
        )
    )
    server = create_server(runtime, host=args.host, port=args.port)

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        LOGGER.info(
            "rerank-gateway listening host=%s port=%s revision=%s",
            args.host,
            server.server_port,
            getattr(runtime.config, "revision", None),
        )
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()
    return 0


def main() -> int:
    """CLI entrypoint for the Rerank Gateway process."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return _run(_parser().parse_args())
    except (ConfigError, OSError, ValueError) as exc:
        LOGGER.error("rerank gateway error: %s", exc)
        sys.stderr.write(f"rerank gateway error: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
