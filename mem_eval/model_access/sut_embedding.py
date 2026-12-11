"""Native embedding provider seams with the existing business attempt policy."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from mem_eval.model_access.common_call import (
    CallPolicy,
    HttpResponse,
    HttpxTransport,
    ModelCallContext,
)
from mem_eval.model_access.embedding_call import (
    EmbeddingCall,
    EmbeddingCallConfig,
    parse_vectors,
)
from mem_eval.model_access.embedding_request import EmbeddingRequest


class ObservedTransport:
    """Wrap an HTTP transport to record each native embedding attempt and usage."""

    def __init__(
        self,
        observe: Callable[..., Any],
        transport: Any | None = None,
        dimensions: int | None = None,
    ) -> None:
        self.observe = observe
        self.transport = transport or HttpxTransport()
        self.last_response: HttpResponse | None = None
        self.attempt = 0
        self.logical_request_id = uuid.uuid4().hex
        self.dimensions = dimensions

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        started = time.perf_counter()
        response: HttpResponse | None = None
        self.attempt += 1
        try:
            response = self.transport.post_json(
                url,
                headers=headers,
                payload=payload,
                timeout=timeout,
            )
            self.last_response = response
            return response
        finally:
            usage, cache, valid_response = self._inspect_response(response, payload)
            prompt_tokens = usage.get("prompt_tokens")
            has_prompt_tokens = isinstance(prompt_tokens, int) and not isinstance(
                prompt_tokens, bool
            )
            usage_status = (
                ("cache" if cache == "hit" else "observed") if has_prompt_tokens else "missing"
            )
            self.observe(
                work_kind="embedding",
                state="succeeded" if valid_response else "failed",
                duration_ms=(time.perf_counter() - started) * 1000,
                usage_status=usage_status,
                usage=usage,
                metadata={
                    "model": payload.get("model"),
                    "cache_status": cache,
                    "http_status": None if response is None else response.status_code,
                    "attempt": self.attempt,
                    "logical_request_id": self.logical_request_id,
                },
            )

    def _inspect_response(
        self,
        response: HttpResponse | None,
        payload: Mapping[str, Any],
    ) -> tuple[dict[str, Any], str, bool]:
        if response is None:
            return {}, "missing", False
        usage: dict[str, Any] = {}
        cache = response.header("X-MemEval-Cache-Status", "bypass")
        valid_response = False
        try:
            decoded = response.json()
            supplied_usage = decoded.get("usage")
            usage = supplied_usage if isinstance(supplied_usage, dict) else {}
            if response.status_code == 200:
                parse_vectors(
                    decoded,
                    expected_count=len(payload["input"]),
                    expected_dimension=self.dimensions,
                )
                valid_response = True
        except (ValueError, KeyError, TypeError):
            valid_response = False
        # Embedding has no generated output tokens. DashScope reports total only.
        total_tokens = usage.get("total_tokens")
        is_int_total = isinstance(total_tokens, int) and not isinstance(total_tokens, bool)
        if is_int_total and "prompt_tokens" not in usage:
            usage = {**usage, "prompt_tokens": total_tokens, "completion_tokens": 0}
        return usage, cache, valid_response


@dataclass(frozen=True)
class OpenAIEmbeddingSeamConfig:
    """Configuration for injecting ``EmbeddingCall`` into native SUT seams."""

    model: str
    dimensions: int
    endpoint: str
    token: str
    policy: CallPolicy


class OpenAIEmbeddingSeam:
    """Native SUT embedding seam backed by ``EmbeddingCall`` and ``ObservedTransport``."""

    def __init__(
        self,
        config: OpenAIEmbeddingSeamConfig,
        *,
        observe: Callable[..., Any],
        transport: Any | None = None,
    ) -> None:
        self.model = config.model
        self.dim = config.dimensions
        self.model_name = f"{config.model}:{config.dimensions}"
        self.endpoint = config.endpoint
        self.token = config.token
        self.policy = config.policy
        self.observe = observe
        self.transport = transport

    def embed(self, texts: Sequence[str], timeout_s: float | None = None) -> list[list[float]]:
        if not texts:
            return []
        transport = ObservedTransport(self.observe, self.transport, self.dim)
        policy = (
            self.policy
            if timeout_s is None
            else replace(
                self.policy,
                deadline_seconds=max(0.001, timeout_s),
                attempt_timeout_seconds=max(0.001, timeout_s),
            )
        )
        call_config = EmbeddingCallConfig(
            endpoint=self.endpoint,
            api_key=self.token,
            policy=policy,
        )
        result = EmbeddingCall(call_config, transport=transport).execute(
            EmbeddingRequest(
                model=self.model,
                inputs=tuple(texts),
                expected_dimensions=self.dim,
            ),
            ModelCallContext(),
        )
        return result.vectors

    def native_transport(
        self,
        url: str,
        headers: Mapping[str, str],
        body: bytes | str,
        timeout: float,
    ) -> tuple[int, bytes]:
        """Keep the native Resurface clipping/normalization and response checks."""
        del url, headers
        payload = json.loads(body)
        transport = ObservedTransport(self.observe, self.transport, self.dim)
        policy = replace(
            self.policy,
            deadline_seconds=max(0.001, timeout),
            attempt_timeout_seconds=max(0.001, timeout),
        )
        call_config = EmbeddingCallConfig(
            endpoint=self.endpoint,
            api_key=self.token,
            policy=policy,
        )
        EmbeddingCall(call_config, transport=transport).execute(
            EmbeddingRequest(
                model=self.model,
                inputs=tuple(payload["input"]),
                expected_dimensions=self.dim,
            ),
            ModelCallContext(),
        )
        response = transport.last_response
        if response is None:
            raise RuntimeError("embedding call completed without an HTTP response")
        return response.status_code, response.body


__all__ = ["ObservedTransport", "OpenAIEmbeddingSeam", "OpenAIEmbeddingSeamConfig"]
