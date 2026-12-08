"""Business-side LLM attempts, retries, deadlines, and response validation."""

from __future__ import annotations

import hashlib
import json
import math
import random
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from .common_call import (
    CallPolicy,
    ContentPolicyRejected,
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
    mark_content_policy_blocked,
    record_content_policy_incident,
    record_protocol_failure,
    sha256_text,
)
from .llm_request import LLMRequest
from .model_io_capture import (
    ModelIOCapture,
    ModelIOCapturePolicy,
    request_component_hashes,
)
from .llm_stage import LLMStage, cache_profile_for_stage, protocol_issue


class LLMResult:
    def __init__(
        self,
        content: str,
        usage: Mapping[str, Any],
        correlation_id: str,
        cache_status: str,
        attempts: int,
    ) -> None:
        self.content = content
        self.usage = dict(usage)
        self.correlation_id = correlation_id
        self.cache_status = cache_status
        self.attempts = attempts


class LLMCall:
    """Execute one logical LLM call as one or more local-Gateway business attempts."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str,
        stage: LLMStage,
        policy: CallPolicy,
        transport: Any,
        audit_file: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        cache_profile: str | None = None,
        response_check: Callable[[str], str] | None = None,
        retry_protocol_issue: bool = False,
    ) -> None:
        if not endpoint:
            raise ValueError("LLM endpoint must be non-empty")
        if not api_key:
            raise ValueError("LLM local API token must be non-empty")
        self._endpoint = endpoint.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self._stage = stage
        self._policy = policy
        self._transport = transport
        self._audit_file = audit_file
        self._sleep = sleep
        self._rng = rng
        if cache_profile is not None and not cache_profile.strip():
            raise ValueError("cache_profile must be non-empty when provided")
        if not isinstance(retry_protocol_issue, bool):
            raise ValueError("retry_protocol_issue must be boolean")
        self._cache_profile = cache_profile
        self._response_check = response_check
        self._retry_protocol_issue = retry_protocol_issue
        self._capture_policy: ModelIOCapturePolicy | None = None
        try:
            self._capture_policy = ModelIOCapturePolicy.from_environment()
        except ValueError:
            pass

    def execute(self, request: LLMRequest, context: ModelCallContext) -> LLMResult:
        context = context.with_correlation_id()
        payload = request.canonical_payload()
        input_hash = request.sha256()
        logical_request_id = context.correlation_id
        cache_profile = self._cache_profile or cache_profile_for_stage(self._stage)
        attempt_cache_profile = cache_profile
        attempt_cache_action = "default"
        component_hashes = request_component_hashes(request)
        capture = (
            ModelIOCapture(self._capture_policy, self._audit_file)
            if self._capture_policy is not None
            else None
        )
        started_at = time.monotonic()
        attempts = 0
        empty_attempts = 0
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
                        "X-Mem2-Cache-Profile": attempt_cache_profile,
                        "X-Mem2-Cache-Action": attempt_cache_action,
                        "X-Mem2-Stage": self._stage.value,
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
                if attempts >= self._policy.max_attempts:
                    break
                self._sleep(self._policy.backoff(attempts, self._rng))
                continue

            try:
                upstream_payload = response.json()
            except ValueError:
                if not 200 <= response.status_code < 300:
                    upstream_payload = {}
                else:
                    failure = ModelCallError(
                        FailureClass.PROTOCOL_INVALID,
                        "local gateway returned a non-JSON response",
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
                    upstream_payload, response.text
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
                if failure_class == FailureClass.CONTENT_POLICY_REJECTED:
                    mark_content_policy_blocked()
                    record_content_policy_incident(
                        stage=self._stage.value,
                        context=context,
                        input_hash=input_hash,
                        status_code=response.status_code,
                        marker_hash=sha256_text(response.text),
                        audit_file=self._audit_file,
                    )
                    raise ContentPolicyRejected(
                        message,
                        attempts=attempts,
                        status_code=response.status_code,
                        provider_type=provider_type,
                        provider_code=provider_code,
                    )
                last_failure = failure
                if not failure_is_immediate(failure_class):
                    if failure_class in {
                        FailureClass.TRANSIENT_UPSTREAM,
                        FailureClass.POOL_UNAVAILABLE,
                    } and attempts < self._policy.max_attempts:
                        self._sleep(self._policy.backoff(attempts, self._rng))
                        continue
                    raise failure
                continue

            try:
                choice = _first_choice(upstream_payload)
            except ModelCallError as exc:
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
            finish_reason = str(choice.get("finish_reason", "") or "")
            message_payload = choice.get("message")
            message_payload = message_payload if isinstance(message_payload, Mapping) else {}
            content = message_payload.get("content")
            content = content if isinstance(content, str) else ""
            usage = upstream_payload.get("usage")
            usage = usage if isinstance(usage, Mapping) else {}
            gateway_fields = gateway_response_fields(response)
            cache_status = str(gateway_fields["cache_status"])

            if finish_reason == "content_filter":
                mark_content_policy_blocked()
                record_content_policy_incident(
                    stage=self._stage.value,
                    context=context,
                    input_hash=input_hash,
                    status_code=response.status_code,
                    marker_hash=sha256_text(json.dumps(upstream_payload, sort_keys=True)),
                    audit_file=self._audit_file,
                )
                failure = ContentPolicyRejected(
                    "upstream rejected the model output via content_filter",
                    attempts=attempts,
                    status_code=response.status_code,
                    provider_type="content_filter",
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

            if finish_reason == "length":
                failure = ModelCallError(
                    FailureClass.LENGTH_TRUNCATED,
                    "model output was truncated because the token limit was reached",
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

            if not content.strip():
                empty_attempts += 1
                failure = ModelCallError(
                    FailureClass.EMPTY_OUTPUT,
                    "model returned an empty response",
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
                last_failure = failure
                if (
                    empty_attempts < self._policy.empty_output_max_attempts
                    and attempts < self._policy.max_attempts
                ):
                    continue
                break

            issue = protocol_issue(self._stage, content)
            if not issue and self._response_check is not None:
                issue = self._response_check(content)
            elapsed_ms = (time.monotonic() - attempt_started) * 1000.0
            capture_status = "write_error"
            if capture is not None:
                capture_status = capture.capture(
                    stage=self._stage,
                    request=request,
                    response=response,
                    assistant_content=content,
                    usage=usage,
                    finish_reason=finish_reason,
                    protocol_issue=issue,
                    context=context,
                    logical_request_id=logical_request_id,
                    business_attempt_id=business_attempt_id,
                    elapsed_ms=elapsed_ms,
                )
            if issue and self._retry_protocol_issue:
                record_protocol_failure(
                    stage=self._stage.value,
                    context=context,
                    input_hash=input_hash,
                    output=content,
                    reason=issue,
                    audit_file=self._audit_file,
                )
                failure = ModelCallError(
                    FailureClass.PROTOCOL_INVALID,
                    f"model response protocol error: {issue}",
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
                    protocol_issue_value=issue,
                )
                last_failure = failure
                if attempts < self._policy.max_attempts:
                    self._sleep(self._policy.backoff(attempts, self._rng))
                    if cache_profile:
                        attempt_cache_profile = cache_profile
                        attempt_cache_action = "refresh"
                    else:
                        attempt_cache_profile = ""
                        attempt_cache_action = "default"
                    continue
                raise failure
            self._audit_success(
                context=context,
                request=request,
                input_hash=input_hash,
                component_hashes=component_hashes,
                logical_request_id=logical_request_id,
                business_attempt_id=business_attempt_id,
                attempt=attempts,
                content=content,
                usage=usage,
                finish_reason=finish_reason,
                protocol_issue_value=issue,
                gateway_fields=gateway_fields,
                io_capture_status=capture_status,
                elapsed_ms=elapsed_ms,
                response=response,
            )
            if issue:
                record_protocol_failure(
                    stage=self._stage.value,
                    context=context,
                    input_hash=input_hash,
                    output=content,
                    reason=issue,
                    audit_file=self._audit_file,
                )
            return LLMResult(
                content=content,
                usage=usage,
                correlation_id=context.correlation_id,
                cache_status=cache_status,
                attempts=attempts,
            )

        raise last_failure or ModelCallError(
            FailureClass.TRANSIENT_UPSTREAM,
            "logical LLM call exhausted its attempt budget",
            attempts=attempts,
        )

    def _audit_success(
        self,
        *,
        context: ModelCallContext,
        request: LLMRequest,
        input_hash: str,
        component_hashes: Mapping[str, str],
        logical_request_id: str,
        business_attempt_id: str,
        attempt: int,
        content: str,
        usage: Mapping[str, Any],
        finish_reason: str,
        protocol_issue_value: str,
        gateway_fields: Mapping[str, Any],
        io_capture_status: str,
        elapsed_ms: float,
        response: HttpResponse,
    ) -> None:
        append_audit(
            {
                "event": "model_call_attempt",
                "category": self._stage.value,
                "stage": self._stage.value,
                "status": "success",
                "attempt": attempt,
                "model": request.model,
                "reasoning_effort": request.reasoning_effort,
                "max_tokens": request.max_tokens,
                "logical_request_id": logical_request_id,
                "business_attempt_id": business_attempt_id,
                "correlation_id": context.correlation_id,
                "correlation_sha256": sha256_text(logical_request_id),
                **context.audit_fields(),
                "input_sha256": input_hash,
                "system_context_sha256": component_hashes[
                    "system_context_sha256"
                ],
                "user_input_sha256": component_hashes["user_input_sha256"],
                "request_semantics_sha256": component_hashes[
                    "request_semantics_sha256"
                ],
                "output_sha256": sha256_text(content),
                "response_body_sha256": hashlib.sha256(response.body).hexdigest(),
                "output_chars": len(content),
                "empty_response": False,
                "usage": dict(usage),
                "finish_reason": finish_reason,
                "protocol_issue": protocol_issue_value,
                "io_capture_status": io_capture_status,
                "http_status": response.status_code,
                **dict(gateway_fields),
                "elapsed_ms": elapsed_ms,
            },
            self._audit_file,
        )

    def _audit_error(
        self,
        *,
        context: ModelCallContext,
        request: LLMRequest,
        input_hash: str,
        logical_request_id: str,
        business_attempt_id: str,
        attempt: int,
        failure: ModelCallError,
        started_at: float,
        response: HttpResponse | None = None,
        protocol_issue_value: str = "",
    ) -> None:
        body = response.text if response is not None else ""
        component_hashes = request_component_hashes(request)
        gateway_fields = (
            gateway_response_fields(response)
            if response is not None
            else {
                "cache_status": "bypass",
                "gateway_cache_action": "default",
                "cache_key_sha256": "",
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
                "category": self._stage.value,
                "stage": self._stage.value,
                "status": "error",
                "failure_class": failure.failure_class.value,
                "attempt": attempt,
                "model": request.model,
                "reasoning_effort": request.reasoning_effort,
                "max_tokens": request.max_tokens,
                "logical_request_id": logical_request_id,
                "business_attempt_id": business_attempt_id,
                "correlation_id": context.correlation_id,
                "correlation_sha256": sha256_text(logical_request_id),
                **context.audit_fields(),
                "input_sha256": input_hash,
                "system_context_sha256": component_hashes[
                    "system_context_sha256"
                ],
                "user_input_sha256": component_hashes["user_input_sha256"],
                "request_semantics_sha256": component_hashes[
                    "request_semantics_sha256"
                ],
                "response_body_sha256": (
                    hashlib.sha256(response.body).hexdigest()
                    if response is not None
                    else ""
                ),
                "response_chars": len(body),
                "protocol_issue": protocol_issue_value,
                "http_status": failure.status_code,
                **dict(gateway_fields),
                "provider_type": failure.provider_type,
                "provider_code": failure.provider_code,
                "elapsed_ms": (time.monotonic() - started_at) * 1000.0,
            },
            self._audit_file,
        )


def _first_choice(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ModelCallError(
            FailureClass.PROTOCOL_INVALID,
            "chat response has no choices",
        )
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ModelCallError(
            FailureClass.PROTOCOL_INVALID,
            "chat response choice is not an object",
        )
    return choice
