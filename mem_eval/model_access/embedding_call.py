"""Business-side embedding attempts and vector protocol validation."""

from __future__ import annotations

import math
import random
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.model_access.common_call import (
    CallPolicy,
    FailureClass,
    HttpResponse,
    ModelCallContext,
    ModelCallError,
    ProviderErrorInfo,
    TransportFailure,
    classify_http_failure,
    error_fields,
    failure_is_immediate,
    gateway_response_fields,
)
from mem_eval.model_access.embedding_request import EmbeddingRequest
from mem_eval.model_access.llm_audit import (
    EmbeddingAttemptMeta,
    write_embedding_error_audit,
    write_embedding_success_audit,
)


@dataclass(frozen=True)
class EmbeddingCallConfig:
    """Configuration for executing one bounded embedding batch call."""

    endpoint: str
    api_key: str
    policy: CallPolicy
    audit_file: Path | None = None

    def __post_init__(self) -> None:
        if not self.endpoint:
            raise ValueError("embedding endpoint must be non-empty")
        if not self.api_key:
            raise ValueError("embedding local API token must be non-empty")


class EmbeddingResult:
    """Validated embedding vectors and metadata returned by one logical call."""

    def __init__(
        self,
        vectors: list[list[float]],
        usage: Mapping[str, Any],
        correlation_id: str,
        cache_status: str,
        attempts: int,
    ) -> None:
        self.vectors = vectors
        self.usage = dict(usage)
        self.correlation_id = correlation_id
        self.cache_status = cache_status
        self.attempts = attempts


class EmbeddingCall:
    """Execute one bounded embedding batch with business-owned retries."""

    def __init__(
        self,
        config: EmbeddingCallConfig,
        *,
        transport: Any,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._config = config
        self._endpoint = config.endpoint.rstrip("/") + "/embeddings"
        self._transport = transport
        self._sleep = sleep
        self._rng = rng

    def execute(self, request: EmbeddingRequest, context: ModelCallContext) -> EmbeddingResult:
        context = context.with_correlation_id()
        input_hash = request.sha256()
        payload = request.canonical_payload()
        started_at = time.monotonic()
        attempts = 0
        last_failure: ModelCallError | None = None

        while attempts < self._config.policy.max_attempts:
            attempts += 1
            attempt_started = time.monotonic()
            meta = EmbeddingAttemptMeta(
                context=context,
                request=request,
                input_hash=input_hash,
                logical_request_id=context.correlation_id,
                business_attempt_id=uuid.uuid4().hex,
                attempt=attempts,
                audit_file=self._config.audit_file,
            )
            response, failure = self._send_attempt(payload, meta, started_at, attempt_started)
            if response is None:
                last_failure = failure
                if attempts >= self._config.policy.max_attempts:
                    break
                continue
            result, http_failure = self._handle_response(response, meta, attempt_started)
            if result is not None:
                return result
            last_failure = http_failure

        raise last_failure or ModelCallError(
            FailureClass.TRANSIENT_UPSTREAM,
            "logical embedding call exhausted its attempt budget",
            attempts=attempts,
        )

    def _send_attempt(
        self,
        payload: Mapping[str, Any],
        meta: EmbeddingAttemptMeta,
        started_at: float,
        attempt_started: float,
    ) -> tuple[HttpResponse | None, ModelCallError | None]:
        try:
            timeout = self._config.policy.attempt_timeout(started_at)
            response = self._transport.post_json(
                self._endpoint,
                headers={
                    "Authorization": f"Bearer {self._config.api_key}",
                    "Content-Type": "application/json",
                    "X-MemEval-Correlation-Id": meta.context.correlation_id,
                    "X-MemEval-Stage": "embedding",
                    "X-MemEval-Request-Timeout-Ms": str(max(1, math.ceil(timeout * 1000))),
                },
                payload=payload,
                timeout=timeout,
            )
            return response, None
        except TransportFailure as exc:
            failure = ModelCallError(
                FailureClass.TRANSIENT_UPSTREAM,
                str(exc),
                attempts=meta.attempt,
            )
            write_embedding_error_audit(meta, failure, attempt_started)
            if meta.attempt < self._config.policy.max_attempts:
                self._sleep(self._config.policy.backoff(meta.attempt, self._rng))
            return None, failure

    def _handle_response(
        self,
        response: HttpResponse,
        meta: EmbeddingAttemptMeta,
        attempt_started: float,
    ) -> tuple[EmbeddingResult | None, ModelCallError | None]:
        payload_response = self._decode_payload(response, meta, attempt_started)
        if not 200 <= response.status_code < 300:
            failure = self._handle_http_error(response, payload_response, meta, attempt_started)
            return None, failure

        try:
            vectors = parse_vectors(
                payload_response,
                expected_count=len(meta.request.inputs),
                expected_dimension=meta.request.expected_dimensions,
            )
        except ValueError as exc:
            failure = ModelCallError(
                FailureClass.PROTOCOL_INVALID,
                str(exc),
                attempts=meta.attempt,
                status_code=response.status_code,
            )
            write_embedding_error_audit(meta, failure, attempt_started, response=response)
            raise failure from exc

        raw_usage = payload_response.get("usage")
        usage = raw_usage if isinstance(raw_usage, Mapping) else {}
        gateway_fields = gateway_response_fields(response)
        write_embedding_success_audit(meta, vectors, usage, attempt_started, gateway_fields)
        return (
            EmbeddingResult(
                vectors=vectors,
                usage=usage,
                correlation_id=meta.context.correlation_id,
                cache_status=str(gateway_fields["cache_status"]),
                attempts=meta.attempt,
            ),
            None,
        )

    @staticmethod
    def _decode_payload(
        response: HttpResponse,
        meta: EmbeddingAttemptMeta,
        attempt_started: float,
    ) -> dict[str, Any]:
        try:
            return response.json()
        except ValueError as exc:
            if not 200 <= response.status_code < 300:
                return {}
            failure = ModelCallError(
                FailureClass.PROTOCOL_INVALID,
                "embedding gateway returned a non-JSON response",
                attempts=meta.attempt,
                status_code=response.status_code,
            )
            write_embedding_error_audit(meta, failure, attempt_started, response=response)
            raise failure from exc

    def _handle_http_error(
        self,
        response: HttpResponse,
        payload_response: Mapping[str, Any],
        meta: EmbeddingAttemptMeta,
        attempt_started: float,
    ) -> ModelCallError:
        failure_class = classify_http_failure(response.status_code, response.text)
        provider_type, provider_code, message = error_fields(payload_response, response.text)
        failure = ModelCallError(
            failure_class,
            message,
            attempts=meta.attempt,
            status_code=response.status_code,
            provider_error=ProviderErrorInfo(provider_type, provider_code),
        )
        write_embedding_error_audit(meta, failure, attempt_started, response=response)
        if failure_is_immediate(failure_class):
            return failure
        if (
            failure_class
            in {
                FailureClass.TRANSIENT_UPSTREAM,
                FailureClass.POOL_UNAVAILABLE,
                FailureClass.INVALID_REQUEST,
            }
            and meta.attempt < self._config.policy.max_attempts
        ):
            self._sleep(self._config.policy.backoff(meta.attempt, self._rng))
            return failure
        raise failure


def _parse_single_vector(
    item: Any,
    *,
    expected_dimension: int | None,
) -> tuple[int | None, list[float]]:
    if not isinstance(item, Mapping):
        raise ValueError("embedding response item must be an object")
    raw_vector = item.get("embedding")
    if not isinstance(raw_vector, list) or not raw_vector:
        raise ValueError("embedding vector must be a non-empty list")
    if expected_dimension is not None and len(raw_vector) != expected_dimension:
        raise ValueError(
            f"embedding dimension mismatch: got {len(raw_vector)}, expected {expected_dimension}"
        )
    vector: list[float] = []
    for value in raw_vector:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("embedding vector contains a non-numeric value")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("embedding vector contains a non-finite value")
        vector.append(number)
    index = item.get("index")
    if index is None:
        return None, vector
    if isinstance(index, bool) or not isinstance(index, int):
        raise ValueError("embedding item index must be an integer")
    return index, vector


def parse_vectors(
    payload: Mapping[str, Any],
    *,
    expected_count: int,
    expected_dimension: int | None,
) -> list[list[float]]:
    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("embedding response data must be a list")
    if len(data) != expected_count:
        raise ValueError(
            f"embedding cardinality mismatch: got {len(data)}, expected {expected_count}"
        )
    indexed = [_parse_single_vector(item, expected_dimension=expected_dimension) for item in data]
    if all(index is None for index, _ in indexed):
        return [vector for _, vector in indexed]
    if any(index is None for index, _ in indexed):
        raise ValueError("embedding response mixes indexed and unindexed items")
    indices = [int(index) for index, _ in indexed if index is not None]
    if sorted(indices) != list(range(expected_count)):
        raise ValueError("embedding response indices are incomplete or duplicated")
    return [vector for _, vector in sorted(indexed, key=lambda pair: int(pair[0] or 0))]


__all__ = ["EmbeddingCall", "EmbeddingCallConfig", "EmbeddingResult", "parse_vectors"]
