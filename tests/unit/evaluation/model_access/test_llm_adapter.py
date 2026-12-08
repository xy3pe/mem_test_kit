import json
import os
import unittest
from unittest.mock import patch

from template.evaluation.model_access.common_call import CallPolicy, HttpResponse
from template.evaluation.model_access.llm_adapter import LLMAdapter
from template.evaluation.model_access.llm_stage import LLMStage


UUID_A = "11111111-1111-4111-8111-111111111111"


class CapturingTransport:
    def __init__(self) -> None:
        self.payload = None

    def post_json(self, url, *, headers, payload, timeout):
        self.payload = dict(payload)
        return HttpResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps(
                {
                    "choices": [
                        {"message": {"content": "ok"}, "finish_reason": "stop"}
                    ],
                    "usage": {"completion_tokens": 1, "prompt_tokens": 1},
                }
            ).encode(),
        )


class ScriptedTransport:
    def __init__(self, contents: list[str]) -> None:
        self.contents = list(contents)
        self.calls: list[dict] = []

    def post_json(self, url, *, headers, payload, timeout):
        self.calls.append(
            {"headers": dict(headers), "payload": dict(payload)}
        )
        return HttpResponse(
            status_code=200,
            headers={
                "content-type": "application/json",
                "x-mem2-cache-status": "miss",
            },
            body=json.dumps(
                {
                    "choices": [
                        {
                            "message": {"content": self.contents.pop(0)},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"completion_tokens": 1, "prompt_tokens": 1},
                }
            ).encode(),
        )


class ThinkingPayloadTests(unittest.TestCase):
    def adapter(
        self,
        model: str,
        *,
        reasoning_effort: str | None,
        thinking_enabled: bool,
    ) -> tuple[LLMAdapter, CapturingTransport]:
        transport = CapturingTransport()
        adapter = LLMAdapter(
            stage=LLMStage.EXTRACT,
            model=model,
            base_url="http://gateway.test/v1",
            api_key="local-token",
            policy=CallPolicy(
                max_attempts=1,
                deadline_seconds=60,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=1,
                backoff_seconds=(0,),
            ),
            reasoning_effort=reasoning_effort,
            thinking_enabled=thinking_enabled,
            transport=transport,
        )
        return adapter, transport

    def test_qwen_disabled_thinking_uses_provider_flag_and_omits_reasoning(self) -> None:
        adapter, transport = self.adapter(
            "Qwen3.8-Flash",
            reasoning_effort="low",
            thinking_enabled=False,
        )
        adapter.chat([{"role": "user", "content": "prompt"}])
        self.assertEqual(transport.payload["enable_thinking"], False)
        self.assertNotIn("thinking", transport.payload)
        self.assertNotIn("reasoning_effort", transport.payload)
        self.assertNotIn("max_tokens", transport.payload)

    def test_non_qwen_disabled_thinking_keeps_existing_parameter(self) -> None:
        adapter, transport = self.adapter(
            "DeepSeek-V4.1-Flash-1017",
            reasoning_effort=None,
            thinking_enabled=False,
        )
        adapter.chat([{"role": "user", "content": "prompt"}])
        self.assertEqual(transport.payload["thinking"], {"type": "disabled"})
        self.assertNotIn("enable_thinking", transport.payload)
        self.assertNotIn("reasoning_effort", transport.payload)

    def test_glm52_disabled_thinking_uses_literal_extra_body_envelope(self) -> None:
        adapter, transport = self.adapter(
            "GLM-5.2",
            reasoning_effort="low",
            thinking_enabled=False,
        )
        adapter.chat([{"role": "user", "content": "prompt"}])
        self.assertEqual(
            transport.payload["extra_body"],
            {"thinking": {"type": "disabled"}},
        )
        self.assertNotIn("thinking", transport.payload)
        self.assertNotIn("reasoning_effort", transport.payload)
        self.assertNotIn("enable_thinking", transport.payload)
        self.assertNotIn("chat_template_kwargs", transport.payload)

    def test_enabled_thinking_keeps_reasoning_effort(self) -> None:
        adapter, transport = self.adapter(
            "DeepSeek-V4.1-Flash-1017",
            reasoning_effort="low",
            thinking_enabled=True,
        )
        adapter.chat([{"role": "user", "content": "prompt"}])
        self.assertEqual(transport.payload["reasoning_effort"], "low")
        self.assertNotIn("thinking", transport.payload)
        self.assertNotIn("enable_thinking", transport.payload)

    def test_extract_json_response_mode_is_an_opt_in_payload_parameter(self) -> None:
        adapter, transport = self.adapter(
            "Qwen3.8-Flash",
            reasoning_effort=None,
            thinking_enabled=False,
        )
        with patch.dict(os.environ, {"EXTRACT_JSON_RESPONSE_MODE": "true"}):
            adapter.chat([{"role": "user", "content": "prompt"}])
        self.assertEqual(
            transport.payload["response_format"], {"type": "json_object"}
        )


class ExtractPassthroughAdapterTests(unittest.TestCase):
    def adapter(self, transport) -> LLMAdapter:
        return LLMAdapter(
            stage=LLMStage.EXTRACT,
            model="Qwen3.8-Flash",
            base_url="http://gateway.test/v1",
            api_key="local-token",
            policy=CallPolicy(
                max_attempts=2,
                deadline_seconds=60,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=1,
                backoff_seconds=(0,),
            ),
            thinking_enabled=False,
            transport=transport,
        )

    def test_literal_uuid_marker_in_user_content_is_forwarded_untouched(self) -> None:
        response = json.dumps(
            [{"content": "User pasted a ticket", "source_id": "1"}]
        )
        transport = ScriptedTransport([response])
        prompt = [
            {"role": "system", "content": "Extract memories."},
            {"role": "user", "content": f"ID 1: ticket log [ID: {UUID_A}]"},
        ]
        result = self.adapter(transport).chat_result(prompt)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(
            call["headers"]["X-Mem2-Cache-Profile"], "exact-chat-v1"
        )
        self.assertEqual(
            call["payload"]["messages"][1]["content"],
            f"ID 1: ticket log [ID: {UUID_A}]",
        )
        self.assertEqual(result.content, response)

    def test_structured_stage_adapter_retries_protocol_issue_with_refresh_and_audits(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from template.evaluation.model_access.common_call import ModelCallError

        with tempfile.TemporaryDirectory() as tmp:
            audit_file = Path(tmp) / "api_audit.jsonl"
            transport = ScriptedTransport(
                ["not-json", '[{"content":"healed","source_id":"1"}]']
            )
            adapter = LLMAdapter(
                stage=LLMStage.EXTRACT,
                model="Qwen3.8-Flash",
                base_url="http://gateway.test/v1",
                api_key="local-token",
                policy=CallPolicy(
                    max_attempts=2,
                    deadline_seconds=60,
                    attempt_timeout_seconds=5,
                    empty_output_max_attempts=1,
                    backoff_seconds=(0,),
                ),
                thinking_enabled=False,
                transport=transport,
                audit_file=audit_file,
            )
            result = adapter.chat_result(
                [{"role": "user", "content": "extract this"}]
            )
            self.assertEqual(result.attempts, 2)
            self.assertEqual(
                transport.calls[0]["headers"]["X-Mem2-Cache-Action"], "default"
            )
            self.assertEqual(
                transport.calls[1]["headers"]["X-Mem2-Cache-Action"], "refresh"
            )
            self.assertEqual(
                transport.calls[1]["headers"]["X-Mem2-Cache-Profile"],
                "exact-chat-v1",
            )

            # When all attempts fail with protocol_issue, error audit records protocol_issue.
            fail_audit = Path(tmp) / "fail_audit.jsonl"
            fail_transport = ScriptedTransport(["still-not-json", "still-bad"])
            fail_adapter = LLMAdapter(
                stage=LLMStage.DEDUP_SINGLE,
                model="Qwen3.8-Flash",
                base_url="http://gateway.test/v1",
                api_key="local-token",
                policy=CallPolicy(
                    max_attempts=2,
                    deadline_seconds=60,
                    attempt_timeout_seconds=5,
                    empty_output_max_attempts=1,
                    backoff_seconds=(0,),
                ),
                thinking_enabled=False,
                transport=fail_transport,
                audit_file=fail_audit,
            )
            with self.assertRaises(ModelCallError):
                fail_adapter.chat_result([{"role": "user", "content": "dedup"}])
            error_rows = [
                json.loads(line)
                for line in fail_audit.read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("event") == "model_call_attempt"
            ]
            self.assertEqual(len(error_rows), 2)
            self.assertEqual(error_rows[0]["protocol_issue"], "invalid_json")
            self.assertEqual(error_rows[1]["protocol_issue"], "invalid_json")


if __name__ == "__main__":
    unittest.main()
