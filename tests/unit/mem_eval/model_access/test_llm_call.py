"""Unit tests for ``LLMCall`` retries, content-policy boundaries, protocol checks, and audit."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mem_eval.model_access.common_call import (
    CallPolicy,
    ContentPolicyIncidentEvent,
    ContentPolicyRejected,
    FailureClass,
    HttpResponse,
    ModelCallContext,
    ModelCallError,
    content_policy_was_blocked,
    mark_content_policy_blocked,
    model_call_boundary,
    record_content_policy_incident,
    reset_content_policy_block,
    sha256_text,
)
from mem_eval.model_access.llm_call import LLMCall, LLMCallConfig
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import (
    LLMStage,
    cache_profile_for_stage,
    parse_cache_bypass_stages,
)


def response(
    status: int,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"content-type": "application/json", **(headers or {})},
        body=json.dumps(payload).encode(),
    )


def raw_response(status: int, body: str) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"Content-Type": "text/plain"},
        body=body.encode(),
    )


def success(
    content: str = '{"decision":"add"}',
    *,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    return response(
        200,
        {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 3},
        },
        headers=headers,
    )


def request() -> LLMRequest:
    return LLMRequest(model="model", messages=({"role": "user", "content": "prompt"},))


class FakeTransport:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        return self.responses.pop(0)


class LLMCallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        reset_content_policy_block()
        self.addCleanup(reset_content_policy_block)

    def _audit_rows(self) -> list[dict[str, Any]]:
        audit_text = (Path(self.temporary.name) / "audit.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in audit_text.splitlines()]

    def call(
        self,
        transport: FakeTransport,
        *,
        max_attempts: int = 3,
        stage: LLMStage = LLMStage.EXTRACT,
        **options: Any,
    ) -> LLMCall:
        sleeps: list[float] | None = options.pop("sleeps", None)
        retry_protocol_issue: bool = options.pop("retry_protocol_issue", False)
        response_check: Callable[[str], str] | None = options.pop("response_check", None)
        captured_sleeps = sleeps if sleeps is not None else []
        config = LLMCallConfig(
            endpoint="http://gateway.test/v1",
            api_key="local-token",
            stage=stage,
            policy=CallPolicy(
                max_attempts=max_attempts,
                deadline_seconds=60,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=2,
                backoff_seconds=(0.25, 0.5),
            ),
            audit_file=Path(self.temporary.name) / "audit.jsonl",
            retry_protocol_issue=retry_protocol_issue,
            response_check=response_check,
        )
        return LLMCall(config, transport=transport, sleep=captured_sleeps.append)

    def test_rate_limit_rotates_immediately_without_backoff(self) -> None:
        transport = FakeTransport(
            [response(429, {"error": {"message": "rate limited"}}), success()]
        )
        sleeps: list[float] = []
        result = self.call(transport, sleeps=sleeps).execute(
            request(), ModelCallContext(run_id="run", sample_id="1")
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(sleeps, [])
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Stage"], "extract")
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Cache-Profile"], "exact-chat-v1")
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Request-Timeout-Ms"], "5000")

    def test_quota_marker_is_distinct_from_rate_limit(self) -> None:
        transport = FakeTransport(
            [response(429, {"error": {"message": "budget has been exceeded"}})]
        )
        with self.assertRaises(ModelCallError) as raised:
            self.call(transport, max_attempts=1).execute(request(), ModelCallContext(run_id="run"))
        self.assertEqual(raised.exception.failure_class, FailureClass.QUOTA_EXCEEDED)
        self.assertEqual(len(transport.calls), 1)

    def test_transient_upstream_uses_full_jitter_backoff(self) -> None:
        transport = FakeTransport([response(503, {"error": {"message": "overloaded"}}), success()])
        sleeps: list[float] = []
        result = self.call(transport, sleeps=sleeps).execute(
            request(), ModelCallContext(run_id="run")
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 0.0)
        self.assertLessEqual(sleeps[0], 0.25)

    def test_non_json_transient_status_is_retried(self) -> None:
        transport = FakeTransport([raw_response(503, "upstream unavailable"), success()])
        sleeps: list[float] = []
        result = self.call(transport, sleeps=sleeps).execute(
            request(), ModelCallContext(run_id="run")
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(sleeps), 1)

    def test_empty_output_has_its_own_attempt_budget(self) -> None:
        transport = FakeTransport([success(""), success(""), success('{"decision":"add"}')])
        with self.assertRaises(ModelCallError) as raised:
            self.call(transport, max_attempts=3).execute(request(), ModelCallContext(run_id="run"))
        self.assertEqual(raised.exception.failure_class, FailureClass.EMPTY_OUTPUT)
        self.assertEqual(len(transport.calls), 2)

    def test_content_policy_rejection_is_sent_once_and_marks_sample(self) -> None:
        body = {
            "error": {
                "type": "DashscopeException",
                "message": "系统检测到输入或生成内容可能包含不安全或敏感内容",
            }
        }
        transport = FakeTransport([response(400, body), success()])
        incident_path = Path(self.temporary.name) / "content_policy_incidents.jsonl"
        with (
            patch.dict(os.environ, {"LME_CONTENT_POLICY_INCIDENTS_PATH": str(incident_path)}),
            self.assertRaises(ContentPolicyRejected),
        ):
            self.call(transport).execute(
                request(),
                ModelCallContext(
                    run_id="run",
                    sample_id="q1",
                    session_id="s2",
                    context_session_ids=("s2",),
                    answer_session_ids=("s2",),
                    metadata={"question_type": "multi-session"},
                ),
            )
        self.assertEqual(len(transport.calls), 1)
        self.assertTrue(content_policy_was_blocked())
        incident = json.loads(incident_path.read_text(encoding="utf-8"))
        self.assertEqual(incident["causal_session"], "s2")
        self.assertEqual(incident["session_attribution"], "exact")
        self.assertEqual(incident["context_session_ids"], ["s2"])
        self.assertEqual(incident["answer_session_ids"], ["s2"])
        self.assertTrue(incident["causal_session_is_answer_session"])
        self.assertTrue(incident["context_contains_answer_session"])
        self.assertEqual(incident["question_type"], "multi-session")

    def test_content_policy_incident_records_context_candidates(self) -> None:
        incident_path = Path(self.temporary.name) / "context-incidents.jsonl"
        record_content_policy_incident(
            ContentPolicyIncidentEvent(
                stage="answer",
                context=ModelCallContext(
                    run_id="run",
                    sample_id="q1",
                    query_id="q1",
                    context_session_ids=("s1", "s2"),
                    answer_session_ids=("s2",),
                    correlation_id="answer-call",
                    metadata={"question_type": "multi-session"},
                ),
                input_hash="a" * 64,
                status_code=400,
                marker_hash="b" * 64,
                audit_file=incident_path,
            )
        )
        incident = json.loads(incident_path.read_text(encoding="utf-8"))
        self.assertEqual(incident["causal_session"], "unknown")
        self.assertEqual(incident["session_attribution"], "context_candidates")
        self.assertEqual(incident["context_session_ids"], ["s1", "s2"])
        self.assertFalse(incident["causal_session_is_answer_session"])
        self.assertTrue(incident["context_contains_answer_session"])

    def test_dedup_incident_does_not_claim_exact_seed_session(self) -> None:
        incident_path = Path(self.temporary.name) / "dedup-incidents.jsonl"
        record_content_policy_incident(
            ContentPolicyIncidentEvent(
                stage="dedup.batch",
                context=ModelCallContext(
                    run_id="run",
                    sample_id="q1",
                    session_id="s1",
                    context_session_ids=("s1",),
                    answer_session_ids=("s1",),
                    correlation_id="dedup-call",
                    metadata={"question_type": "single-session-user"},
                ),
                input_hash="a" * 64,
                status_code=400,
                marker_hash="b" * 64,
                audit_file=incident_path,
            )
        )
        incident = json.loads(incident_path.read_text(encoding="utf-8"))
        self.assertEqual(incident["causal_session"], "unknown")
        self.assertEqual(incident["session_attribution"], "context_candidates")
        self.assertFalse(incident["causal_session_is_answer_session"])
        self.assertTrue(incident["context_contains_answer_session"])

    def test_other_400_is_not_retried(self) -> None:
        transport = FakeTransport([response(400, {"error": {"message": "bad request"}}), success()])
        with self.assertRaises(ModelCallError) as raised:
            self.call(transport).execute(request(), ModelCallContext(run_id="run"))
        self.assertEqual(raised.exception.failure_class, FailureClass.INVALID_REQUEST)
        self.assertEqual(len(transport.calls), 1)

    def test_content_policy_marker_is_promoted_when_inner_code_swallows_it(self) -> None:
        with (
            self.assertRaises(ContentPolicyRejected),
            model_call_boundary(ModelCallContext(run_id="run")),
        ):
            mark_content_policy_blocked()
        self.assertFalse(content_policy_was_blocked())

    def test_lowercase_gateway_headers_are_audited_without_losing_metadata(self) -> None:
        transport = FakeTransport(
            [
                success(
                    headers={
                        "x-memeval-cache-status": "hit",
                        "x-memeval-key-id": "opaque-key",
                        "x-memeval-key-state": "cache",
                        "x-memeval-scheduler-reason": "cache_hit",
                        "x-memeval-admission-wait-ms": "0",
                        "x-memeval-upstream-elapsed-ms": "0",
                    }
                )
            ]
        )
        self.call(transport).execute(
            request(),
            ModelCallContext(run_id="run", correlation_id="corr"),
        )
        row = json.loads((Path(self.temporary.name) / "audit.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(row["cache_status"], "hit")
        self.assertEqual(row["gateway_key_id"], "opaque-key")
        self.assertEqual(row["gateway_key_state"], "cache")
        self.assertEqual(row["gateway_scheduler_reason"], "cache_hit")
        self.assertEqual(row["gateway_admission_wait_ms"], 0.0)
        self.assertEqual(row["gateway_upstream_elapsed_ms"], 0.0)
        self.assertEqual(row["logical_request_id"], "corr")
        self.assertEqual(row["correlation_sha256"], sha256_text("corr"))
        self.assertTrue(row["business_attempt_id"])

    def test_retry_keeps_logical_id_and_changes_business_attempt_id(self) -> None:
        transport = FakeTransport(
            [response(429, {"error": {"message": "rate limited"}}), success()]
        )
        with patch(
            "mem_eval.model_access.llm_call.uuid.uuid4",
            side_effect=[
                SimpleNamespace(hex="attempt-1"),
                SimpleNamespace(hex="attempt-2"),
            ],
        ) as uuid4:
            self.call(transport, max_attempts=2).execute(
                request(),
                ModelCallContext(run_id="run", correlation_id="logical"),
            )
        self.assertEqual(uuid4.call_count, 2)
        rows = self._audit_rows()
        self.assertEqual([row["logical_request_id"] for row in rows], ["logical", "logical"])
        self.assertEqual([row["business_attempt_id"] for row in rows], ["attempt-1", "attempt-2"])

    def test_explicit_dedup_stage_capture_is_linked_to_success_audit(self) -> None:
        transport = FakeTransport([success('[{"decision":"add"}]')])
        env = {
            "MODEL_IO_CAPTURE_ENABLED": "true",
            "MODEL_IO_CAPTURE_STAGES": "dedup.batch",
            "MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE": "32",
            "MODEL_IO_CAPTURE_MAX_CASE_BYTES": "262144",
        }
        with patch.dict(os.environ, env, clear=False):
            self.call(transport, stage=LLMStage.DEDUP_BATCH).execute(
                request(),
                ModelCallContext(run_id="run", correlation_id="capture-corr"),
            )
        audit_file = Path(self.temporary.name) / "audit.jsonl"
        audit_row = json.loads(audit_file.read_text(encoding="utf-8"))
        capture_path = audit_file.parent / "diagnostics/model_io_capture.jsonl"
        capture_row = json.loads(capture_path.read_text(encoding="utf-8"))
        self.assertEqual(audit_row["io_capture_status"], "captured")
        self.assertEqual(capture_row["request_sha256"], audit_row["input_sha256"])
        self.assertEqual(capture_row["business_attempt_id"], audit_row["business_attempt_id"])

    def test_protocol_failure_retries_only_when_enabled(self) -> None:
        key_hex = "a" * 64
        transport = FakeTransport(
            [
                success(
                    "not-json",
                    headers={
                        "X-MemEval-Cache-Status": "hit",
                        "X-MemEval-Cache-Action": "default",
                        "X-MemEval-Cache-Key-Sha256": key_hex,
                    },
                ),
                success(
                    '[{"content":"ok"}]',
                    headers={
                        "X-MemEval-Cache-Status": "miss",
                        "X-MemEval-Cache-Action": "refresh",
                        "X-MemEval-Cache-Key-Sha256": key_hex,
                    },
                ),
            ]
        )
        result = self.call(transport, retry_protocol_issue=True).execute(
            request(), ModelCallContext(run_id="run")
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Cache-Profile"], "exact-chat-v1")
        self.assertEqual(transport.calls[0]["headers"]["X-MemEval-Cache-Action"], "default")
        self.assertEqual(transport.calls[1]["headers"]["X-MemEval-Cache-Profile"], "exact-chat-v1")
        self.assertEqual(transport.calls[1]["headers"]["X-MemEval-Cache-Action"], "refresh")
        rows = self._audit_rows()
        model_rows = [row for row in rows if row.get("event") == "model_call_attempt"]
        self.assertEqual(len(model_rows), 2)
        self.assertEqual(model_rows[0]["cache_key_sha256"], key_hex)
        self.assertEqual(model_rows[1]["gateway_cache_action"], "refresh")

    def test_protocol_failure_is_audited_without_resending(self) -> None:
        transport = FakeTransport([success("not json")])
        result = self.call(transport, stage=LLMStage.EXTRACT).execute(
            request(), ModelCallContext(run_id="run", correlation_id="corr")
        )
        self.assertEqual(result.content, "not json")
        self.assertEqual(len(transport.calls), 1)
        rows = self._audit_rows()
        self.assertEqual([row["status"] for row in rows], ["success", "parse_failure"])

    def test_per_stage_cache_bypass_env_clears_profile_only_for_selected_stages(self) -> None:
        with patch.dict(os.environ, {"EVAL_LLM_CACHE_BYPASS_STAGES": "answer, judge"}, clear=False):
            self.assertEqual(cache_profile_for_stage(LLMStage.ANSWER), "")
            self.assertEqual(cache_profile_for_stage(LLMStage.JUDGE), "")
            self.assertEqual(cache_profile_for_stage(LLMStage.EXTRACT), "exact-chat-v1")
            answer_transport = FakeTransport([success("42")])
            self.call(answer_transport, stage=LLMStage.ANSWER).execute(
                request(), ModelCallContext(run_id="run")
            )
            self.assertEqual(answer_transport.calls[0]["headers"]["X-MemEval-Cache-Profile"], "")
            extract_transport = FakeTransport([success('[{"content":"ok"}]')])
            self.call(extract_transport, stage=LLMStage.EXTRACT).execute(
                request(), ModelCallContext(run_id="run")
            )
            self.assertEqual(
                extract_transport.calls[0]["headers"]["X-MemEval-Cache-Profile"], "exact-chat-v1"
            )

        with patch.dict(os.environ, {"MINI8_LLM_CACHE_BYPASS_STAGES": "answer"}, clear=False):
            os.environ.pop("EVAL_LLM_CACHE_BYPASS_STAGES", None)
            self.assertEqual(cache_profile_for_stage(LLMStage.ANSWER), "")
            self.assertEqual(cache_profile_for_stage(LLMStage.JUDGE), "exact-chat-v1")

        with patch.dict(
            os.environ,
            {
                "MINI8_LLM_CACHE_BYPASS_STAGES": "answer",
                "EVAL_LLM_CACHE_BYPASS_STAGES": "",
            },
            clear=False,
        ):
            self.assertEqual(cache_profile_for_stage(LLMStage.ANSWER), "exact-chat-v1")

        self.assertEqual(parse_cache_bypass_stages("all"), frozenset(LLMStage))
        self.assertEqual(parse_cache_bypass_stages("*"), frozenset(LLMStage))
        with self.assertRaises(ValueError):
            parse_cache_bypass_stages("answer,not_a_stage")


if __name__ == "__main__":
    unittest.main()
