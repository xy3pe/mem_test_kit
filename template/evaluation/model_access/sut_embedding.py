"""Native embedding provider seams with the existing business attempt policy."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import replace
from typing import Any, Callable, Mapping

from .common_call import CallPolicy, HttpxTransport, ModelCallContext
from .embedding_call import EmbeddingCall, _parse_vectors
from .embedding_request import EmbeddingRequest


class ObservedTransport:
    def __init__(self, observe: Callable, transport: Any | None = None, dimensions: int | None = None) -> None:
        self.observe = observe
        self.transport = transport or HttpxTransport()
        self.last_response = None
        self.attempt = 0
        self.logical_request_id = uuid.uuid4().hex
        self.dimensions = dimensions

    def post_json(self, url: str, *, headers: Mapping, payload: Mapping, timeout: float):
        started = time.perf_counter()
        response = None
        self.attempt += 1
        try:
            response = self.transport.post_json(url, headers=headers, payload=payload, timeout=timeout)
            self.last_response = response
            return response
        finally:
            usage: dict = {}
            cache = "missing"
            valid_response = False
            if response is not None:
                cache = response.header("X-Mem2-Cache-Status", "bypass")
                try:
                    decoded = response.json()
                    supplied_usage = decoded.get("usage")
                    usage = supplied_usage if isinstance(supplied_usage, dict) else {}
                    if response.status_code == 200:
                        _parse_vectors(decoded, expected_count=len(payload["input"]), expected_dimension=self.dimensions)
                        valid_response = True
                except (ValueError, KeyError, TypeError):
                    pass
                # Embedding has no generated output tokens. DashScope reports total only.
                if type(usage.get("total_tokens")) is int and "prompt_tokens" not in usage:
                    usage = {**usage, "prompt_tokens": usage["total_tokens"], "completion_tokens": 0}
            self.observe(
                work_kind="embedding",
                state="succeeded" if valid_response else "failed",
                duration_ms=(time.perf_counter() - started) * 1000,
                usage_status=("cache" if cache == "hit" else "observed") if type(usage.get("prompt_tokens")) is int else "missing",
                usage=usage,
                metadata={"model": payload.get("model"), "cache_status": cache,
                          "http_status": None if response is None else response.status_code,
                          "attempt": self.attempt, "logical_request_id": self.logical_request_id},
            )


class OpenAIEmbeddingSeam:
    def __init__(self, *, model: str, dimensions: int, endpoint: str, token: str,
                 observe: Callable, policy: CallPolicy, transport: Any | None = None) -> None:
        self.model, self.dim = model, dimensions
        self.model_name = f"{model}:{dimensions}"
        self.endpoint, self.token = endpoint, token
        self.observe, self.policy, self.transport = observe, policy, transport

    def embed(self, texts, timeout_s=None):
        if not texts:
            return []
        transport = ObservedTransport(self.observe, self.transport, self.dim)
        policy = self.policy if timeout_s is None else replace(self.policy, deadline_seconds=max(0.001, timeout_s), attempt_timeout_seconds=max(0.001, timeout_s))
        result = EmbeddingCall(
            endpoint=self.endpoint, api_key=self.token, policy=policy,
            transport=transport,
        ).execute(EmbeddingRequest(model=self.model, inputs=tuple(texts), expected_dimensions=self.dim), ModelCallContext())
        return result.vectors

    def native_transport(self, url, headers, body, timeout):
        """Keep the native Resurface clipping/normalization and response checks."""
        payload = json.loads(body)
        transport = ObservedTransport(self.observe, self.transport, self.dim)
        policy = replace(self.policy, deadline_seconds=max(0.001, timeout), attempt_timeout_seconds=max(0.001, timeout))
        EmbeddingCall(endpoint=self.endpoint, api_key=self.token, policy=policy, transport=transport).execute(
            EmbeddingRequest(model=self.model, inputs=tuple(payload["input"]), expected_dimensions=self.dim),
            ModelCallContext(),
        )
        response = transport.last_response
        return response.status_code, response.body


__all__ = ["ObservedTransport", "OpenAIEmbeddingSeam"]
