import json
import unittest

from template.evaluation.model_access.common_call import CallPolicy, HttpResponse
from template.evaluation.model_access.llm_adapter import LLMAdapter
from template.evaluation.model_access.llm_stage import LLMStage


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


if __name__ == "__main__":
    unittest.main()
