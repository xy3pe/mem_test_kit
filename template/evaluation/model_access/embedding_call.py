"""Business-side embedding attempts and vector protocol validation."""

from __future__ import annotations

import hashlib
import math
import random
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from .common_call import (
    CallPolicy,
    FailureClass,
    HttpResponse,
    ModelCallContext,
    ModelCallError,
    TransportFailure,
    append_audit,
    classify_http_failure,
    error_fields,
    failure_is_immediate,
    gateway_response_fields,
    sha256_text,
)
from .embedding_request import EmbeddingRequest


class EmbeddingResult:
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
        *,
        endpoint: str,
        api_key: str,
        policy: CallPolicy,
        transport: Any,
        audit_file: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        if not endpoint:
            raise ValueError("embedding endpoint must be non-empty")
        if not api_key:
            raise ValueError("embedding local API token must be non-empty")
        self._endpoint = endpoint.rstrip("/") + "/embeddings"
        self._api_key = api_key
        self._policy = policy
        self._transport = transport
        self._audit_file = audit_file
        self._sleep = sleep
        self._rng = rng

    def execute(
        self,
        request: EmbeddingRequest,
        context: ModelCallContext,
    ) -> EmbeddingResult:
        context = context.with_correlation_id()
        input_hash = request.sha256()
        logical_request_id = context.correlation_id
        payload = request.canonical_payload()
        started_at = time.monotonic()
        attempts = 0
        last_failure: ModelCallError | None = None

        while attempts < self._policy.max_attempts:
            attempts += 1
            attempt_started = time.monotonic()
            business_attempt_id = uuid.uuid4().hex
            try:
                timeout = self._policy.attempt_timeout(started_at)
                response = self._transport.post_json(
                    self._endpoint,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                        "X-Mem2-Correlation-Id": context.correlation_id,
                        "X-Mem2-Stage": "embedding",
                        "X-Mem2-Request-Timeout-Ms": str(
                            max(1, math.ceil(timeout * 1000))
                        ),
                    },
                    payload=payload,
                    timeout=timeout,
                )
            except TransportFailure as exc:
                failure = ModelCallError(
                    FailureClass.TRANSIENT_UPSTREAM,
                    str(exc),
                    attempts=attempts,
                )
                self._audit_error(
                    context=context,
                    request=request,
                    input_hash=input_hash,
                    logical_request_id=logical_request_id,
                    business_attempt_id=business_attempt_id,
                    attempt=attempts,
                    failure=failure,
                    started_at=attempt_started,
                )
                last_failure = failure
                if attempts < self._policy.max_attempts:
                    self._sleep(self._policy.backoff(attempts, self._rng))
                    continue
                break

            try:
                payload_response = response.json()
            except ValueError:
                if not 200 <= response.status_code < 300:
                    payload_response = {}
                else:
                    failure = ModelCallError(
                        FailureClass.PROTOCOL_INVALID,
                        "embedding gateway returned a non-JSON response",
                        attempts=attempts,
                        status_code=response.status_code,
                    )
                    self._audit_error(
                        context=context,
                        request=request,
                        input_hash=input_hash,
                        logical_request_id=logical_request_id,
                        business_attempt_id=business_attempt_id,
                        attempt=attempts,
                        failure=failure,
                        started_at=attempt_started,
                        response=response,
                    )
                    raise failure

            if not 200 <= response.status_code < 300:
                failure_class = classify_http_failure(
                    response.status_code, response.text
                )
                provider_type, provider_code, message = error_fields(
                    payload_response, response.text
                )
                failure = ModelCallError(
                    failure_class,
                    message,
                    attempts=attempts,
                    status_code=response.status_code,
                    provider_type=provider_type,
                    provider_code=provider_code,
                )
                self._audit_error(
                    context=context,
                    request=request,
                    input_hash=input_hash,
                    logical_request_id=logical_request_id,
                    business_attempt_id=business_attempt_id,
                    attempt=attempts,
                    failure=failure,
                    started_at=attempt_started,
                    response=response,
                )
                last_failure = failure
                if failure_is_immediate(failure_class):
                    continue
                if failure_class in {
                    FailureClass.TRANSIENT_UPSTREAM,
                    FailureClass.POOL_UNAVAILABLE,
                    FailureClass.INVALID_REQUEST,
                } and attempts < self._policy.max_attempts:
                    self._sleep(self._policy.backoff(attempts, self._rng))
                    continue
                raise failure

            try:
                vectors = _parse_vectors(
                    payload_response,
                    expected_count=len(request.inputs),
                    expected_dimension=request.expected_dimensions,
                )
            except ValueError as exc:
                failure = ModelCallError(
                    FailureClass.PROTOCOL_INVALID,
                    str(exc),
                    attempts=attempts,
                    status_code=response.status_code,
                )
                self._audit_error(
                    context=context,
                    request=request,
                    input_hash=input_hash,
                    logical_request_id=logical_request_id,
                    business_attempt_id=business_attempt_id,
                    attempt=attempts,
                    failure=failure,
                    started_at=attempt_started,
                    response=response,
                )
                raise failure

            usage = payload_response.get("usage")
            usage = usage if isinstance(usage, Mapping) else {}
            gateway_fields = gateway_response_fields(response)
            cache_status = str(gateway_fields["cache_status"])
            self._audit_success(
                context=context,
                request=request,
                input_hash=input_hash,
                logical_request_id=logical_request_id,
                business_attempt_id=business_attempt_id,
                attempt=attempts,
                vectors=vectors,
                usage=usage,
                started_at=attempt_started,
                gateway_fields=gateway_fields,
            )
            return EmbeddingResult(
                vectors=vectors,
                usage=usage,
                correlation_id=context.correlation_id,
                cache_status=cache_status,
                attempts=attempts,
            )

        raise last_failure or ModelCallError(
            FailureClass.TRANSIENT_UPSTREAM,
            "logical embedding call exhausted its attempt budget",
            attempts=attempts,
        )

    def _audit_success(
        self,
        *,
        context: ModelCallContext,
        request: EmbeddingRequest,
        input_hash: str,
        logical_request_id: str,
        business_attempt_id: str,
        attempt: int,
        vectors: list[list[float]],
        usage: Mapping[str, Any],
        started_at: float,
        gateway_fields: Mapping[str, Any],
    ) -> None:
        append_audit(
            {
                "event": "model_call_attempt",
                "category": "embedding",
                "stage": "embedding",
                "status": "success",
                "attempt": attempt,
                "model": request.model,
                "logical_request_id": logical_request_id,
                "business_attempt_id": business_attempt_id,
                "correlation_id": context.correlation_id,
                "correlation_sha256": sha256_text(logical_request_id),
                **context.audit_fields(),
                "input_sha256": input_hash,
                "input_count": len(request.inputs),
                "output_count": len(vectors),
                "dimension": len(vectors[0]) if vectors else 0,
                "usage": dict(usage),
                **dict(gateway_fields),
                "elapsed_ms": (time.monotonic() - started_at) * 1000.0,
            },
            self._audit_file,
        )

    def _audit_error(
        self,
        *,
        context: ModelCallContext,
        request: EmbeddingRequest,
        input_hash: str,
        logical_request_id: str,
        business_attempt_id: str,
        attempt: int,
        failure: ModelCallError,
        started_at: float,
        response: HttpResponse | None = None,
    ) -> None:
        response_body = response.text if response is not None else ""
        gateway_fields = (
            gateway_response_fields(response)
            if response is not None
            else {
                "cache_status": "bypass",
                "gateway_key_id": "",
                "gateway_key_state": "",
                "gateway_scheduler_reason": "",
                "gateway_admission_wait_ms": None,
                "gateway_upstream_elapsed_ms": None,
            }
        )
        append_audit(
            {
                "event": "model_call_attempt",
                "category": "embedding",
                "stage": "embedding",
                "status": "error",
                "failure_class": failure.failure_class.value,
                "attempt": attempt,
                "model": request.model,
                "logical_request_id": logical_request_id,
                "business_attempt_id": business_attempt_id,
                "correlation_id": context.correlation_id,
                "correlation_sha256": sha256_text(logical_request_id),
                **context.audit_fields(),
                "input_sha256": input_hash,
                "input_count": len(request.inputs),
                "response_body_sha256": (
                    hashlib.sha256(response.body).hexdigest()
                    if response is not None
                    else ""
                ),
                "http_status": failure.status_code,
                **dict(gateway_fields),
                "provider_type": failure.provider_type,
                "provider_code": failure.provider_code,
                "elapsed_ms": (time.monotonic() - started_at) * 1000.0,
            },
            self._audit_file,
        )


def _parse_vectors(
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
    indexed: list[tuple[int | None, list[float]]] = []
    for position, item in enumerate(data):
        if not isinstance(item, Mapping):
            raise ValueError("embedding response item must be an object")
        raw_vector = item.get("embedding")
        if not isinstance(raw_vector, list) or not raw_vector:
            raise ValueError("embedding vector must be a non-empty list")
        if expected_dimension is not None and len(raw_vector) != expected_dimension:
            raise ValueError(
                f"embedding dimension mismatch: got {len(raw_vector)}, "
                f"expected {expected_dimension}"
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
            indexed.append((None, vector))
            continue
        if isinstance(index, bool) or not isinstance(index, int):
            raise ValueError("embedding item index must be an integer")
        indexed.append((index, vector))
    if all(index is None for index, _ in indexed):
        return [vector for _, vector in indexed]
    if any(index is None for index, _ in indexed):
        raise ValueError("embedding response mixes indexed and unindexed items")
    indices = [int(index) for index, _ in indexed]
    if sorted(indices) != list(range(expected_count)):
        raise ValueError("embedding response indices are incomplete or duplicated")
    return [vector for _, vector in sorted(indexed, key=lambda item: int(item[0]))]
