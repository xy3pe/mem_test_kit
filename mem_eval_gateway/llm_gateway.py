"""LLM Gateway process: transparent single forwarding and cooldown-only key lifecycle."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
from collections.abc import Callable, Mapping
from typing import Any

from .config import ConfigError, load_gateway_manifest, load_llm_config
from .runtime import (
    GatewayError,
    GatewayHTTPServer,
    GatewayRequestHandler,
    GatewayRuntime,
    GatewayRuntimeSettings,
    KeyRecord,
    KeySpec,
    KeyState,
)

LOGGER = logging.getLogger(__name__)


class LLMGatewayRuntime(GatewayRuntime):
    """LLM-specific Gateway runtime with model-alias routing and cooldown-only key lifecycle."""

    provider = "llm"
    business_path = "/v1/chat/completions"
    requires_static_upstream = False

    def key_specs_for_config(self, config: Any) -> tuple[KeySpec, ...]:
        """Build KeySpec tuples binding each credential to its upstream and inflight cap."""
        _ = self
        return tuple(
            KeySpec(
                id=credential.id,
                value=credential.api_key,
                upstream=credential.upstream,
                max_inflight=credential.max_inflight,
            )
            for credential in config.credentials
        )

    def effective_timeout_seconds(self, headers: Mapping[str, str]) -> float:
        """Cap caller timeout header by top-level LLM request_timeout_seconds."""
        requested = super().effective_timeout_seconds(headers)
        with self._config_lock:
            config = self.config
        if config is None:
            return requested
        return min(requested, float(config.request_timeout_seconds))

    @staticmethod
    def _canonical_model_id(body: bytes, config: Any) -> str:
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise GatewayError(
                400,
                "invalid_request",
                "invalid_request_body",
                "request body must be a JSON object",
            ) from exc
        if not isinstance(payload, dict):
            raise GatewayError(
                400,
                "invalid_request",
                "invalid_request_body",
                "request body must be a JSON object",
            )
        model = payload.get("model")
        if not isinstance(model, str) or not model.strip():
            raise GatewayError(
                400,
                "invalid_request",
                "model_alias_missing",
                "request model must be a non-empty string",
            )
        alias = model.strip()
        canonical_model_id = config.model_routes.get(alias)
        if canonical_model_id is None:
            raise GatewayError(
                400,
                "invalid_request",
                "model_alias_not_found",
                f"no upstream is configured for model alias {alias!r}",
            )
        return canonical_model_id

    def cache_model_identity(self, body: bytes, config: Any) -> str:
        """Return endpoint-agnostic logical model namespace for the requested model alias."""
        canonical_model_id = self._canonical_model_id(body, config)
        matching_namespaces = {
            upstream.cache_namespace
            for upstream in config.upstreams
            if upstream.canonical_model_id == canonical_model_id
        }
        if len(matching_namespaces) == 1:
            return next(iter(matching_namespaces))
        return canonical_model_id

    def key_filter_for_request(
        self,
        body: bytes,
        config: Any,
    ) -> Callable[[KeyRecord], bool]:
        """Restrict key selection to credentials whose upstream serves the canonical model."""
        canonical_model_id = self._canonical_model_id(body, config)
        return lambda record: (
            record.upstream is not None and record.upstream.canonical_model_id == canonical_model_id
        )

    def upstream_body_for_record(self, record: KeyRecord, body: bytes) -> bytes:
        """Rewrite only the request model field to the selected upstream's provider model."""
        _ = self
        if record.upstream is None:
            raise RuntimeError("LLM credential is missing an upstream")
        payload = json.loads(body)
        payload["model"] = record.upstream.model
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def quota_probe_body_for_record(self, record: KeyRecord) -> bytes | None:
        """Rewrite quota probe payload model for the selected upstream."""
        payload = self.quota_probe_payload
        if payload is None:
            return None
        return self.upstream_body_for_record(record, payload)

    def upstream_timeout_seconds_for_record(
        self,
        record: KeyRecord,
        remaining_seconds: float,
    ) -> float:
        """Cap upstream timeout by the selected upstream's configured timeout."""
        _ = self
        if record.upstream is None:
            return remaining_seconds
        return min(remaining_seconds, record.upstream.request_timeout_seconds)

    def apply_config(self, config: Any) -> None:
        """Apply LLM config and recover persisted non-schedulable states (cooldown-only policy)."""
        super().apply_config(config)
        if self.pool is not None and self.pool.recover_states(
            {
                KeyState.EXHAUSTED,
                KeyState.QUOTA_EXCEEDED,
                KeyState.PROBING,
            }
        ):
            self.state_store.save(self.pool)

    def _cool_key(
        self,
        record: KeyRecord,
        *,
        status: int,
        event: str,
        rotation: str,
    ) -> bool:
        if self.pool is None or self.config is None:
            raise RuntimeError("LLM runtime pool or config is not initialized")
        transitioned = self.pool.mark_rate_limited(
            record,
            self.config.rate_limit_cooldown_seconds,
        )
        if transitioned:
            self.audit_key_transition(event, record, status)
            self.metrics.rotation(rotation)
        return transitioned

    def mark_auth_failure(self, record: KeyRecord) -> bool:
        """Cool the key on auth failure (cooldown-only LLM lifecycle)."""
        return self._cool_key(
            record,
            status=401,
            event="upstream_key_auth_cooldown",
            rotation="auth",
        )

    def transition_transport_error(self, record: KeyRecord, status: int, code: str) -> bool:
        """Cool the key on upstream timeout or transport errors."""
        _ = code
        rotation = "timeout" if status == 504 else "transport"
        return self._cool_key(
            record,
            status=status,
            event="upstream_key_error_cooldown",
            rotation=rotation,
        )

    def transition_response(self, record: KeyRecord, status: int, body_text: str) -> bool:
        """Cool the key on 429, 401/403, 408/425, and 5xx upstream statuses."""
        _ = body_text
        if status == 429:
            return self._cool_key(
                record,
                status=status,
                event="upstream_key_rate_limited",
                rotation="rate_limit",
            )
        if status in {401, 403}:
            return self._cool_key(
                record,
                status=status,
                event="upstream_key_auth_cooldown",
                rotation="auth",
            )
        if status in {408, 425}:
            return self._cool_key(
                record,
                status=status,
                event="upstream_key_error_cooldown",
                rotation="timeout",
            )
        if status >= 500:
            return self._cool_key(
                record,
                status=status,
                event="upstream_key_error_cooldown",
                rotation="upstream_error",
            )
        return False


class LLMGatewayHandler(GatewayRequestHandler):
    """HTTP handler serving /v1/chat/completions over LLMGatewayRuntime."""

    @property
    def business_path(self) -> str:
        """Return LLM chat completions route."""
        return "/v1/chat/completions"


def create_server(
    runtime: LLMGatewayRuntime,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> GatewayHTTPServer:
    """Create a GatewayHTTPServer bound to an LLMGatewayRuntime."""
    server = GatewayHTTPServer((host, int(port)), LLMGatewayHandler)
    server.runtime = runtime
    return server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", required=True, type=int)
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
        GatewayRuntimeSettings(
            upstream_url=None,
            local_tokens=list(provider.local_tokens),
            config_path=args.config,
            state_file=args.state_file,
            audit_jsonl=args.audit_jsonl,
            loader=load_llm_config,
            default_timeout_seconds=args.default_timeout_seconds,
            quota_probe_payload_file=args.quota_probe_payload,
        )
    )
    server = create_server(runtime, host=args.host, port=args.port)

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        LOGGER.info(
            "llm-gateway listening host=%s port=%s revision=%s",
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
    """CLI entrypoint for the LLM Gateway process."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return _run(_parser().parse_args())
    except (ConfigError, OSError, ValueError) as exc:
        LOGGER.error("llm gateway error: %s", exc)
        sys.stderr.write(f"llm gateway error: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
