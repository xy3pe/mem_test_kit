import json
import os
import unittest
from unittest.mock import patch

from template.evaluation.model_access.common_call import CallPolicy, HttpResponse
from template.evaluation.model_access.llm_adapter import LLMAdapter
from template.evaluation.model_access.llm_stage import LLMStage


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
PLACEHOLDER_A = "__MEM2_SOURCE_000001__"
UNKNOWN_PLACEHOLDER = "__MEM2_SOURCE_999999__"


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


class SourceIdAdapterTests(unittest.TestCase):
    def adapter(self, transport, *, attempts: int = 2) -> LLMAdapter:
        return LLMAdapter(
            stage=LLMStage.EXTRACT,
            model="Qwen3.8-Flash",
            base_url="http://gateway.test/v1",
            api_key="local-token",
            policy=CallPolicy(
                max_attempts=attempts,
                deadline_seconds=60,
                attempt_timeout_seconds=5,
                empty_output_max_attempts=1,
                backoff_seconds=(0,),
            ),
            thinking_enabled=False,
            normalize_extract_source_ids=True,
            transport=transport,
        )

    @staticmethod
    def response(source_id: str) -> str:
        return json.dumps(
            [{"content": "candidate", "source_id": source_id, "confidence": 1.0}]
        )

    @staticmethod
    def prompt(source_id: str) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": "Extract memories."},
            {"role": "user", "content": f"[ID: {source_id}]\nmemory"},
        ]

    def test_request_uses_placeholder_and_response_restores_current_uuid(self) -> None:
        transport = ScriptedTransport([self.response(PLACEHOLDER_A)])
        content = self.adapter(transport).chat(self.prompt(UUID_A))
        call = transport.calls[0]
        self.assertIn(PLACEHOLDER_A, call["payload"]["messages"][1]["content"])
        self.assertNotIn(UUID_A, call["payload"]["messages"][1]["content"])
        self.assertEqual(
            call["headers"]["X-Mem2-Cache-Profile"], "exact-chat-v1"
        )
        self.assertIn(UUID_A, content)
        self.assertNotIn(PLACEHOLDER_A, content)

    def test_different_uuid_produces_same_upstream_prompt(self) -> None:
        transport = ScriptedTransport(
            [self.response(PLACEHOLDER_A), self.response(PLACEHOLDER_A)]
        )
        self.adapter(transport).chat(self.prompt(UUID_A))
        first_prompt = transport.calls[0]["payload"]["messages"]
        self.adapter(transport).chat(self.prompt(UUID_B))
        self.assertEqual(transport.calls[1]["payload"]["messages"], first_prompt)

    def test_unknown_source_id_retries_until_valid_response(self) -> None:
        transport = ScriptedTransport(
            [self.response(UNKNOWN_PLACEHOLDER), self.response(PLACEHOLDER_A)]
        )
        result = self.adapter(transport, attempts=2).chat_result(
            self.prompt(UUID_A)
        )
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertIn(UUID_A, result.content)


if __name__ == "__main__":
    unittest.main()
