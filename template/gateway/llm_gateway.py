"""LLM Gateway process: transparent single forwarding and LLM key lifecycle."""

from __future__ import annotations

import argparse
import signal
import sys
from typing import Any

from .config import ConfigError, load_gateway_manifest, load_llm_config
from .runtime import (
    GatewayHTTPServer,
    GatewayRequestHandler,
    GatewayRuntime,
    KeyRecord,
    next_quota_reset_monotonic,
)
from .shared import is_quota_marker


class LLMGatewayRuntime(GatewayRuntime):
    provider = "llm"
    business_path = "/v1/chat/completions"

    def transition_response(
        self, record: KeyRecord, status: int, body_text: str
    ) -> bool:
        assert self.pool is not None
        assert self.config is not None
        if status == 429 and is_quota_marker(status, body_text):
            if self.pool.mark_quota_exceeded(
                record,
                next_quota_reset_monotonic(
                    self.config.quota_reset_time,
                    self.config.quota_reset_timezone,
                ),
            ):
                self.audit_key_transition(
                    "upstream_key_quota_exceeded", record, status
                )
                self.metrics.rotation("quota")
            return True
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


class LLMGatewayHandler(GatewayRequestHandler):
    @property
    def business_path(self) -> str:
        return "/v1/chat/completions"


def create_server(
    runtime: LLMGatewayRuntime,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> GatewayHTTPServer:
    server = GatewayHTTPServer((host, int(port)), LLMGatewayHandler)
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
    parser.add_argument("--quota-probe-payload", required=True)
    parser.add_argument("--default-timeout-seconds", type=float, default=1800.0)
    return parser


def _run(args: argparse.Namespace) -> int:
    providers = load_gateway_manifest(args.manifest)
    provider = providers["llm"]
    runtime = LLMGatewayRuntime(
        upstream_url=args.upstream_url,
        local_tokens=list(provider.local_tokens),
        config_path=args.config,
        state_file=args.state_file,
        audit_jsonl=args.audit_jsonl,
        loader=load_llm_config,
        default_timeout_seconds=args.default_timeout_seconds,
        quota_probe_payload_file=args.quota_probe_payload,
    )
    server = create_server(runtime, host=args.host, port=args.port)

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        print(
            f"llm-gateway listening host={args.host} port={server.server_port} "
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
        print(f"llm gateway error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
