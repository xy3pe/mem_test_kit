"""Unit tests for bounded stage-filtered LLM IO diagnostic capture."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.model_access.common_call import HttpResponse, ModelCallContext
from mem_eval.model_access.llm_request import LLMRequest
from mem_eval.model_access.llm_stage import LLMStage
from mem_eval.model_access.model_io_capture import (
    CaptureEvent,
    ModelIOCapture,
    ModelIOCapturePolicy,
)


def response(payload: dict[str, Any] | None = None, *, status: int = 200) -> HttpResponse:
    body = json.dumps(
        payload
        or {
            "choices": [{"message": {"content": '{"decision":"add"}'}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 7},
        }
    ).encode()
    return HttpResponse(
        status_code=status,
        headers={
            "content-type": "application/json",
            "x-memeval-cache-status": "bypass",
            "x-memeval-key-id": "key-opaque",
            "x-memeval-key-state": "active",
            "x-memeval-scheduler-reason": "least_inflight_round_robin",
            "x-memeval-admission-wait-ms": "2.500",
            "x-memeval-upstream-elapsed-ms": "12.000",
        },
        body=body,
    )


def request() -> LLMRequest:
    return LLMRequest(
        model="dedup-model",
        messages=(
            {"role": "system", "content": "Dedup candidates with stable ids."},
            {"role": "user", "content": "uuid=secret-candidate-content"},
        ),
        reasoning_effort="high",
        temperature=0.0,
    )


class ModelIOCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.audit_file = self.root / "api_audit.jsonl"

    @staticmethod
    def policy(
        *,
        enabled: bool = True,
        stages: frozenset[LLMStage] = frozenset({LLMStage.DEDUP_BATCH, LLMStage.DEDUP_SINGLE}),
        max_cases: int = 32,
        max_bytes: int = 262144,
    ) -> ModelIOCapturePolicy:
        return ModelIOCapturePolicy(
            enabled=enabled,
            stages=stages,
            max_cases_per_stage=max_cases,
            max_case_bytes=max_bytes,
        )

    def capture(
        self,
        policy: ModelIOCapturePolicy,
        *,
        stage: LLMStage = LLMStage.DEDUP_BATCH,
        protocol_issue: str = "",
        response_value: HttpResponse | None = None,
        usage: dict[str, Any] | None = None,
    ) -> tuple[str, ModelIOCapture]:
        capture = ModelIOCapture(policy, self.audit_file)
        status = capture.capture(
            CaptureEvent(
                stage=stage,
                request=request(),
                response=response_value or response(),
                assistant_content='{"decision":"add"}',
                usage=usage or {"total_tokens": 7},
                finish_reason="stop",
                protocol_issue=protocol_issue,
                context=ModelCallContext(
                    run_id="run",
                    sample_attempt="s000/attempt1",
                    sample_id="s000",
                    stage_execution_id="stage-1",
                ),
                logical_request_id="logical-1",
                business_attempt_id="business-1",
                elapsed_ms=15.5,
            )
        )
        return status, capture

    def test_disabled_policy_does_not_create_diagnostics_file(self) -> None:
        status, capture = self.capture(self.policy(enabled=False))
        self.assertEqual(status, "not_selected")
        self.assertFalse(capture.path.exists())

    def test_only_explicit_stage_is_captured(self) -> None:
        status, capture = self.capture(
            self.policy(stages=frozenset({LLMStage.DEDUP_SINGLE})),
            stage=LLMStage.DEDUP_BATCH,
        )
        self.assertEqual(status, "not_selected")
        self.assertFalse(capture.path.exists())

    def test_capture_is_complete_correlated_and_private(self) -> None:
        status, capture = self.capture(self.policy())
        self.assertEqual(status, "captured")
        self.assertEqual(stat.S_IMODE(capture.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(capture.path.parent.stat().st_mode), 0o700)
        row = json.loads(capture.path.read_text(encoding="utf-8"))
        self.assertEqual(row["schema_version"], 1)
        self.assertEqual(row["event"], "model_io_capture")
        self.assertEqual(row["capture_seq"], 1)
        self.assertEqual(row["stage"], "dedup.batch")
        self.assertEqual(row["logical_request_id"], "logical-1")
        self.assertEqual(row["business_attempt_id"], "business-1")
        self.assertEqual(row["request"]["model"], "dedup-model")
        self.assertEqual(row["request"]["messages"], list(request().messages))
        self.assertEqual(row["assistant_content"], '{"decision":"add"}')
        self.assertEqual(row["gateway"]["cache_status"], "bypass")
        self.assertEqual(row["gateway"]["key_id"], "key-opaque")
        self.assertEqual(
            row["response_body_sha256"],
            hashlib.sha256(response().body).hexdigest(),
        )
        self.assertNotIn("Authorization", json.dumps(row))
        self.assertNotIn("local-token", json.dumps(row))

    def test_case_limit_is_shared_by_capture_instances(self) -> None:
        policy = self.policy(max_cases=1)
        first, _ = self.capture(policy)
        second, capture = self.capture(policy)
        self.assertEqual(first, "captured")
        self.assertEqual(second, "limit_reached")
        self.assertEqual(len(capture.path.read_text(encoding="utf-8").splitlines()), 1)

    def test_oversized_case_is_skipped_without_partial_fixture(self) -> None:
        status, capture = self.capture(self.policy(max_bytes=32))
        self.assertEqual(status, "too_large")
        self.assertFalse(capture.path.exists())

    def test_protocol_issue_is_preserved(self) -> None:
        status, capture = self.capture(self.policy(), protocol_issue="expected_json_array")
        self.assertEqual(status, "captured")
        row = json.loads(capture.path.read_text(encoding="utf-8"))
        self.assertEqual(row["protocol_issue"], "expected_json_array")

    def test_unserializable_capture_is_a_nonfatal_write_error(self) -> None:
        status, capture = self.capture(self.policy(), usage={"invalid": object()})
        self.assertEqual(status, "write_error")
        self.assertFalse(capture.path.exists())

    def test_policy_is_parsed_from_environment(self) -> None:
        env = {
            "MODEL_IO_CAPTURE_ENABLED": "true",
            "MODEL_IO_CAPTURE_STAGES": "dedup.single",
            "MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE": "4",
            "MODEL_IO_CAPTURE_MAX_CASE_BYTES": "1024",
        }
        with patch.dict(os.environ, env, clear=False):
            policy = ModelIOCapturePolicy.from_environment()
        self.assertTrue(policy.enabled)
        self.assertEqual(policy.stages, frozenset({LLMStage.DEDUP_SINGLE}))
        self.assertEqual(policy.max_cases_per_stage, 4)
        self.assertEqual(policy.max_case_bytes, 1024)


if __name__ == "__main__":
    unittest.main()
