import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.model_access.common_call import (
    CallPolicy,
    ContentPolicyRejected,
    FailureClass,
    HttpResponse,
    ModelCallContext,
    ModelCallError,
    content_policy_was_blocked,
    mark_content_policy_blocked,
    model_call_boundary,
    reset_content_policy_block,
)
from template.evaluation.model_access.llm_call import LLMCall
from template.evaluation.model_access.llm_request import LLMRequest
from template.evaluation.model_access.llm_stage import LLMStage


def response(status: int, payload: dict) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"Content-Type": "application/json"},
        body=json.dumps(payload).encode(),
    )


def raw_response(status: int, body: str) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"Content-Type": "text/plain"},
        body=body.encode(),
    )


def success(content: str = '{"decision":"add"}') -> HttpResponse:
    return response(
        200,
        {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 3},
        },
    )


def request() -> LLMRequest:
    return LLMRequest(
        model="model",
        messages=({"role": "user", "content": "prompt"},),
    )


class FakeTransport:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post_json(self, url, *, headers, payload, timeout):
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

    def call(
        self,
        transport: FakeTransport,
        *,
        max_attempts: int = 3,
        stage: LLMStage = LLMStage.EXTRACT,
        sleeps: list[float] | None = None,
    ) -> LLMCall:
        captured_sleeps = sleeps if sleeps is not None else []
        return LLMCall(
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
            transport=transport,
            audit_file=Path(self.temporary.name) / "audit.jsonl",
            sleep=captured_sleeps.append,
        )

    def test_rate_limit_rotates_immediately_without_backoff(self) -> None:
        transport = FakeTransport(
            [
                response(429, {"error": {"message": "rate limited"}}),
                success(),
            ]
        )
        sleeps: list[float] = []
        result = self.call(transport, sleeps=sleeps).execute(
            request(), ModelCallContext(run_id="run", sample_id="1")
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(sleeps, [])
        self.assertEqual(transport.calls[0]["headers"]["X-Mem2-Stage"], "extract")
        self.assertEqual(
            transport.calls[0]["headers"]["X-Mem2-Cache-Profile"],
            "extract-v1",
        )
        self.assertEqual(
            transport.calls[0]["headers"]["X-Mem2-Request-Timeout-Ms"],
            "5000",
        )

    def test_quota_marker_is_distinct_from_rate_limit(self) -> None:
        transport = FakeTransport(
            [
                response(
                    429,
                    {"error": {"message": "budget has been exceeded"}},
                )
            ]
        )
        with self.assertRaises(ModelCallError) as raised:
            self.call(transport, max_attempts=1).execute(
                request(), ModelCallContext(run_id="run")
            )
        self.assertEqual(raised.exception.failure_class, FailureClass.QUOTA_EXCEEDED)
        self.assertEqual(len(transport.calls), 1)

    def test_transient_upstream_uses_full_jitter_backoff(self) -> None:
        transport = FakeTransport(
            [
                response(503, {"error": {"message": "overloaded"}}),
                success(),
            ]
        )
        sleeps: list[float] = []
        result = self.call(transport, sleeps=sleeps).execute(
            request(), ModelCallContext(run_id="run")
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 0.0)
        self.assertLessEqual(sleeps[0], 0.25)

    def test_non_json_transient_status_is_retried(self) -> None:
        transport = FakeTransport(
            [raw_response(503, "upstream unavailable"), success()]
        )
        sleeps: list[float] = []
        result = self.call(transport, sleeps=sleeps).execute(
            request(), ModelCallContext(run_id="run")
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(sleeps), 1)

    def test_empty_output_has_its_own_attempt_budget(self) -> None:
        transport = FakeTransport(
            [success(""), success(""), success('{"decision":"add"}')]
        )
        with self.assertRaises(ModelCallError) as raised:
            self.call(transport, max_attempts=3).execute(
                request(), ModelCallContext(run_id="run")
            )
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
        with self.assertRaises(ContentPolicyRejected):
            self.call(transport).execute(request(), ModelCallContext(run_id="run"))
        self.assertEqual(len(transport.calls), 1)
        self.assertTrue(content_policy_was_blocked())

    def test_other_400_is_not_retried(self) -> None:
        transport = FakeTransport(
            [response(400, {"error": {"message": "bad request"}}), success()]
        )
        with self.assertRaises(ModelCallError) as raised:
            self.call(transport).execute(request(), ModelCallContext(run_id="run"))
        self.assertEqual(raised.exception.failure_class, FailureClass.INVALID_REQUEST)
        self.assertEqual(len(transport.calls), 1)


    def test_content_policy_marker_is_promoted_when_inner_code_swallows_it(self) -> None:
        with self.assertRaises(ContentPolicyRejected):
            with model_call_boundary(ModelCallContext(run_id="run")):
                mark_content_policy_blocked()
        self.assertFalse(content_policy_was_blocked())

    def test_protocol_failure_is_audited_without_resending(self) -> None:
        transport = FakeTransport([success("not json")])
        result = self.call(transport, stage=LLMStage.EXTRACT).execute(
            request(), ModelCallContext(run_id="run", correlation_id="corr")
        )
        self.assertEqual(result.content, "not json")
        self.assertEqual(len(transport.calls), 1)
        rows = [
            json.loads(line)
            for line in (Path(self.temporary.name) / "audit.jsonl")
            .read_text()
            .splitlines()
        ]
        self.assertEqual([row["status"] for row in rows], ["success", "parse_failure"])


if __name__ == "__main__":
    unittest.main()
