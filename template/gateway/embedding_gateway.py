"""Embedding Gateway process: transparent forwarding with RPM/TPM admission."""

from __future__ import annotations

import argparse
import json
import math
import signal
import sys
from typing import Any

from .config import ConfigError, load_embedding_config, load_gateway_manifest
from .runtime import (
    GatewayHTTPServer,
    GatewayRequestHandler,
    GatewayRuntime,
    KeyRecord,
)
from .shared import GatewayError


class EmbeddingGatewayRuntime(GatewayRuntime):
    provider = "embedding"
    business_path = "/v1/embeddings"

    def transition_response(
        self, record: KeyRecord, status: int, body_text: str
    ) -> bool:
        assert self.pool is not None
        assert self.config is not None
        if status == 429:
            if self.pool.mark_rate_limited(
                record,
                self.config.rate_limit_cooldown_seconds,
            ):
                self.audit_key_transition(
                    "upstream_key_rate_limited", record, status
                )
                self.metrics.rotation("rate_limit")
            return True
        if status in {401, 403}:
            if self.pool.mark_exhausted(record):
                self.audit_key_transition(
                    "upstream_key_auth_failure", record, status
                )
                self.metrics.rotation("auth")
            return True
        return False


def estimate_embedding_tokens(body: bytes) -> int:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_embedding_request",
            "embedding request body must be a JSON object",
        ) from exc
    if not isinstance(payload, dict):
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_embedding_request",
            "embedding request body must be a JSON object",
        )
    values = payload.get("input")
    if isinstance(values, str):
        texts = [values]
    elif isinstance(values, list) and all(isinstance(item, str) for item in values):
        texts = values
    else:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_embedding_input",
            "input must be a string or list of strings",
        )
    if not texts:
        raise GatewayError(
            400,
            "invalid_request",
            "invalid_embedding_input",
            "input must not be empty",
        )
    return max(1, math.ceil(sum(len(text.encode("utf-8")) for text in texts) / 3))


class EmbeddingGatewayHandler(GatewayRequestHandler):
    @property
    def business_path(self) -> str:
        return "/v1/embeddings"

    def estimate_tokens(self, body: bytes) -> int:
        return estimate_embedding_tokens(body)


def create_server(
    runtime: EmbeddingGatewayRuntime,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> GatewayHTTPServer:
    server = GatewayHTTPServer((host, int(port)), EmbeddingGatewayHandler)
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
    provider = providers["embedding"]
    runtime = EmbeddingGatewayRuntime(
        upstream_url=args.upstream_url,
        local_tokens=list(provider.local_tokens),
        config_path=args.config,
        state_file=args.state_file,
        audit_jsonl=args.audit_jsonl,
        loader=load_embedding_config,
        default_timeout_seconds=args.default_timeout_seconds,
    )
    server = create_server(runtime, host=args.host, port=args.port)

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        print(
            f"embedding-gateway listening host={args.host} port={server.server_port} "
            f"revision={getattr(runtime.config, 'revision', None)}",
            flush=True,
        )
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()
    return 0


def main() -> int:
    try:
        return _run(_parser().parse_args())
    except (ConfigError, OSError, ValueError) as exc:
        print(f"embedding gateway error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
