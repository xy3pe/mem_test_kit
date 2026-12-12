"""Business-side LLM attempts, retries, deadlines, and response validation."""

from __future__ import annotations

import json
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
    ContentPolicyIncidentEvent,
    ContentPolicyRejected,
    FailureClass,
    HttpResponse,
    ModelCallContext,
    ModelCallError,
    ProtocolFailureEvent,
    ProviderErrorInfo,
    TransportFailure,
    classify_http_failure,
    error_fields,
    failure_is_immediate,
    gateway_response_fields,
    mark_content_policy_blocked,
    record_content_policy_incident,
    record_protocol_failure,
    sha256_text,
)
from mem_eval.model_access.llm_audit import (
    LLMAttemptMeta,
    LLMSuccessAudit,
    write_llm_error_audit,
    write_llm_success_audit,
)
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import LLMStage, cache_profile_for_stage, protocol_issue
from mem_eval.model_access.model_io_capture import (
    CaptureEvent,
    ModelIOCapture,
    ModelIOCapturePolicy,
    request_component_hashes,
)


@dataclass(frozen=True)
class LLMCallConfig:
    """Configuration for executing one logical LLM call through the local gateway."""

    endpoint: str
    api_key: str
    stage: LLMStage
    policy: CallPolicy
    audit_file: Path | None = None
    cache_profile: str | None = None
    response_check: Callable[[str], str] | None = None
    retry_protocol_issue: bool = False

    def __post_init__(self) -> None:
        if not self.endpoint:
            raise ValueError("LLM endpoint must be non-empty")
        if not self.api_key:
            raise ValueError("LLM local API token must be non-empty")
        if self.cache_profile is not None and not self.cache_profile.strip():
            raise ValueError("cache_profile must be non-empty when provided")
        if not isinstance(self.retry_protocol_issue, bool):
            raise ValueError("retry_protocol_issue must be boolean")


class LLMResult:
    """Validated chat-completion result returned by one logical LLM call."""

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


@dataclass
class _AttemptState:
    base_cache_profile: str
    capture: ModelIOCapture | None = None
    attempts: int = 0
    empty_attempts: int = 0
    cache_profile: str = ""
    cache_action: str = "default"
    last_failure: ModelCallError | None = None


@dataclass(frozen=True)
class _ParsedResponse:
    content: str
    usage: Mapping[str, Any]
    finish_reason: str
    response: HttpResponse
    attempt_started: float


class LLMCall:
    """Execute one logical LLM call as one or more local-Gateway business attempts."""

    def __init__(
        self,
        config: LLMCallConfig,
        *,
        transport: Any,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._config = config
        self._endpoint = config.endpoint.rstrip("/") + "/chat/completions"
        self._transport = transport
        self._sleep = sleep
        self._rng = rng
        self._capture_policy: ModelIOCapturePolicy | None = None
        try:
            self._capture_policy = ModelIOCapturePolicy.from_environment()
        except ValueError:
            self._capture_policy = None

    def execute(self, request: LLMRequest, context: ModelCallContext) -> LLMResult:
        context = context.with_correlation_id()
        payload = request.canonical_payload()
        input_hash = request.sha256()
        component_hashes = request_component_hashes(request)
        base_cache_profile = self._config.cache_profile or cache_profile_for_stage(
            self._config.stage
        )
        capture = (
            ModelIOCapture(self._capture_policy, self._config.audit_file)
            if self._capture_policy is not None
            else None
        )
        started_at = time.monotonic()
        state = _AttemptState(
            base_cache_profile=base_cache_profile,
            capture=capture,
            cache_profile=base_cache_profile,
        )

        while state.attempts < self._config.policy.max_attempts:
            state.attempts += 1
            attempt_started = time.monotonic()
            meta = LLMAttemptMeta(
                stage=self._config.stage,
                context=context,
                request=request,
                input_hash=input_hash,
                component_hashes=component_hashes,
                logical_request_id=context.correlation_id,
                business_attempt_id=uuid.uuid4().hex,
                attempt=state.attempts,
                audit_file=self._config.audit_file,
            )
            response = self._send_attempt(payload, meta, state, started_at, attempt_started)
            if response is None:
                if state.attempts >= self._config.policy.max_attempts:
                    break
                continue
            result = self._handle_response(response, meta, state, attempt_started)
            if result is not None:
                return result
            if (
                state.last_failure is not None
                and state.last_failure.failure_class == FailureClass.EMPTY_OUTPUT
                and state.empty_attempts >= self._config.policy.empty_output_max_attempts
            ):
                break

        raise state.last_failure or ModelCallError(
            FailureClass.TRANSIENT_UPSTREAM,
            "logical LLM call exhausted its attempt budget",
            attempts=state.attempts,
        )

    def _send_attempt(
        self,
        payload: Mapping[str, Any],
        meta: LLMAttemptMeta,
        state: _AttemptState,
        started_at: float,
        attempt_started: float,
    ) -> HttpResponse | None:
        try:
            timeout = self._config.policy.attempt_timeout(started_at)
            return self._transport.post_json(
                self._endpoint,
                headers={
                    "Authorization": f"Bearer {self._config.api_key}",
                    "Content-Type": "application/json",
                    "X-MemEval-Correlation-Id": meta.context.correlation_id,
                    "X-MemEval-Cache-Profile": state.cache_profile,
                    "X-MemEval-Cache-Action": state.cache_action,
                    "X-MemEval-Stage": self._config.stage.value,
                    "X-MemEval-Request-Timeout-Ms": str(max(1, math.ceil(timeout * 1000))),
                },
                payload=payload,
                timeout=timeout,
            )
        except TransportFailure as exc:
            failure = ModelCallError(
                FailureClass.TRANSIENT_UPSTREAM,
                str(exc),
                attempts=state.attempts,
            )
            write_llm_error_audit(meta, failure, attempt_started)
            state.last_failure = failure
            if state.attempts < self._config.policy.max_attempts:
                self._sleep(self._config.policy.backoff(state.attempts, self._rng))
            return None

    def _handle_response(
        self,
        response: HttpResponse,
        meta: LLMAttemptMeta,
        state: _AttemptState,
        attempt_started: float,
    ) -> LLMResult | None:
        upstream_payload = self._decode_payload(response, meta, attempt_started)
        if not 200 <= response.status_code < 300:
            self._handle_http_error(response, upstream_payload, meta, state, attempt_started)
            return None

        choice = self._extract_choice(upstream_payload, response, meta, attempt_started)
        finish_reason = str(choice.get("finish_reason", "") or "")
        message_payload = choice.get("message")
        message_map = message_payload if isinstance(message_payload, Mapping) else {}
        raw_content = message_map.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        raw_usage = upstream_payload.get("usage")
        usage = raw_usage if isinstance(raw_usage, Mapping) else {}

        self._check_finish_reason(finish_reason, upstream_payload, response, meta, attempt_started)
        if not content.strip():
            state.empty_attempts += 1
            failure = ModelCallError(
                FailureClass.EMPTY_OUTPUT,
                "model returned an empty response",
                attempts=meta.attempt,
                status_code=response.status_code,
            )
            write_llm_error_audit(meta, failure, attempt_started, response=response)
            state.last_failure = failure
            return None

        parsed = _ParsedResponse(
            content=content,
            usage=usage,
            finish_reason=finish_reason,
            response=response,
            attempt_started=attempt_started,
        )
        return self._finalize_content(parsed, meta, state)

    @staticmethod
    def _decode_payload(
        response: HttpResponse,
        meta: LLMAttemptMeta,
        attempt_started: float,
    ) -> dict[str, Any]:
        try:
            return response.json()
        except ValueError as exc:
            if not 200 <= response.status_code < 300:
                return {}
            failure = ModelCallError(
                FailureClass.PROTOCOL_INVALID,
                "local gateway returned a non-JSON response",
                attempts=meta.attempt,
                status_code=response.status_code,
            )
            write_llm_error_audit(meta, failure, attempt_started, response=response)
            raise failure from exc

    def _handle_http_error(
        self,
        response: HttpResponse,
        upstream_payload: Mapping[str, Any],
        meta: LLMAttemptMeta,
        state: _AttemptState,
        attempt_started: float,
    ) -> None:
        failure_class = classify_http_failure(response.status_code, response.text)
        provider_type, provider_code, message = error_fields(upstream_payload, response.text)
        provider_error = ProviderErrorInfo(provider_type, provider_code)
        failure = ModelCallError(
            failure_class,
            message,
            attempts=meta.attempt,
            status_code=response.status_code,
            provider_error=provider_error,
        )
        write_llm_error_audit(meta, failure, attempt_started, response=response)
        if failure_class == FailureClass.CONTENT_POLICY_REJECTED:
            mark_content_policy_blocked()
            record_content_policy_incident(
                ContentPolicyIncidentEvent(
                    stage=self._config.stage.value,
                    context=meta.context,
                    input_hash=meta.input_hash,
                    status_code=response.status_code,
                    marker_hash=sha256_text(response.text),
                    audit_file=self._config.audit_file,
                )
            )
            raise ContentPolicyRejected(
                message,
                attempts=meta.attempt,
                status_code=response.status_code,
                provider_error=provider_error,
            )
        state.last_failure = failure
        if failure_is_immediate(failure_class):
            return
        if (
            failure_class in {FailureClass.TRANSIENT_UPSTREAM, FailureClass.POOL_UNAVAILABLE}
            and meta.attempt < self._config.policy.max_attempts
        ):
            self._sleep(self._config.policy.backoff(meta.attempt, self._rng))
            return
        raise failure

    @staticmethod
    def _extract_choice(
        upstream_payload: Mapping[str, Any],
        response: HttpResponse,
        meta: LLMAttemptMeta,
        attempt_started: float,
    ) -> Mapping[str, Any]:
        try:
            return _first_choice(upstream_payload)
        except ModelCallError as exc:
            failure = ModelCallError(
                FailureClass.PROTOCOL_INVALID,
                str(exc),
                attempts=meta.attempt,
                status_code=response.status_code,
            )
            write_llm_error_audit(meta, failure, attempt_started, response=response)
            raise failure from exc

    def _check_finish_reason(
        self,
        finish_reason: str,
        upstream_payload: Mapping[str, Any],
        response: HttpResponse,
        meta: LLMAttemptMeta,
        attempt_started: float,
    ) -> None:
        if finish_reason == "content_filter":
            mark_content_policy_blocked()
            record_content_policy_incident(
                ContentPolicyIncidentEvent(
                    stage=self._config.stage.value,
                    context=meta.context,
                    input_hash=meta.input_hash,
                    status_code=response.status_code,
                    marker_hash=sha256_text(json.dumps(upstream_payload, sort_keys=True)),
                    audit_file=self._config.audit_file,
                )
            )
            failure: ModelCallError = ContentPolicyRejected(
                "upstream rejected the model output via content_filter",
                attempts=meta.attempt,
                status_code=response.status_code,
                provider_error=ProviderErrorInfo(provider_type="content_filter"),
            )
            write_llm_error_audit(meta, failure, attempt_started, response=response)
            raise failure
        if finish_reason == "length":
            failure = ModelCallError(
                FailureClass.LENGTH_TRUNCATED,
                "model output was truncated because the token limit was reached",
                attempts=meta.attempt,
                status_code=response.status_code,
            )
            write_llm_error_audit(meta, failure, attempt_started, response=response)
            raise failure

    def _finalize_content(
        self,
        parsed: _ParsedResponse,
        meta: LLMAttemptMeta,
        state: _AttemptState,
    ) -> LLMResult | None:
        issue = protocol_issue(self._config.stage, parsed.content)
        if not issue and self._config.response_check is not None:
            issue = self._config.response_check(parsed.content)
        elapsed_ms = (time.monotonic() - parsed.attempt_started) * 1000.0
        capture_status = (
            state.capture.capture(
                CaptureEvent(
                    stage=self._config.stage,
                    request=meta.request,
                    response=parsed.response,
                    assistant_content=parsed.content,
                    usage=parsed.usage,
                    finish_reason=parsed.finish_reason,
                    protocol_issue=issue,
                    context=meta.context,
                    logical_request_id=meta.logical_request_id,
                    business_attempt_id=meta.business_attempt_id,
                    elapsed_ms=elapsed_ms,
                )
            )
            if state.capture is not None
            else "write_error"
        )
        if issue and self._config.retry_protocol_issue:
            self._handle_protocol_retry(issue, parsed, meta, state)
            return None
        gateway_fields = gateway_response_fields(parsed.response)
        write_llm_success_audit(
            meta,
            LLMSuccessAudit(
                content=parsed.content,
                usage=parsed.usage,
                finish_reason=parsed.finish_reason,
                protocol_issue_value=issue,
                gateway_fields=gateway_fields,
                io_capture_status=capture_status,
                elapsed_ms=elapsed_ms,
                response=parsed.response,
            ),
        )
        if issue:
            record_protocol_failure(
                ProtocolFailureEvent(
                    stage=self._config.stage.value,
                    context=meta.context,
                    input_hash=meta.input_hash,
                    output=parsed.content,
                    reason=issue,
                    audit_file=self._config.audit_file,
                )
            )
        return LLMResult(
            content=parsed.content,
            usage=parsed.usage,
            correlation_id=meta.context.correlation_id,
            cache_status=str(gateway_fields["cache_status"]),
            attempts=meta.attempt,
        )

    def _handle_protocol_retry(
        self,
        issue: str,
        parsed: _ParsedResponse,
        meta: LLMAttemptMeta,
        state: _AttemptState,
    ) -> None:
        record_protocol_failure(
            ProtocolFailureEvent(
                stage=self._config.stage.value,
                context=meta.context,
                input_hash=meta.input_hash,
                output=parsed.content,
                reason=issue,
                audit_file=self._config.audit_file,
            )
        )
        failure = ModelCallError(
            FailureClass.PROTOCOL_INVALID,
            f"model response protocol error: {issue}",
            attempts=meta.attempt,
            status_code=parsed.response.status_code,
        )
        write_llm_error_audit(
            meta,
            failure,
            parsed.attempt_started,
            response=parsed.response,
            protocol_issue_value=issue,
        )
        state.last_failure = failure
        if meta.attempt < self._config.policy.max_attempts:
            self._sleep(self._config.policy.backoff(meta.attempt, self._rng))
            if state.base_cache_profile:
                state.cache_profile = state.base_cache_profile
                state.cache_action = "refresh"
            else:
                state.cache_profile = ""
                state.cache_action = "default"
            return
        raise failure


def _first_choice(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ModelCallError(FailureClass.PROTOCOL_INVALID, "chat response has no choices")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ModelCallError(
            FailureClass.PROTOCOL_INVALID,
            "chat response choice is not an object",
        )
    return choice


__all__ = ["LLMCall", "LLMCallConfig", "LLMResult"]
