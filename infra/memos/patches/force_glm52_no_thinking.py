#!/usr/bin/env python3
"""Enforce GLM-5.2 no-thinking controls in the fixed MemOS source tree."""

from __future__ import annotations

import json
import sys

from pathlib import Path


DISABLED_THINKING_BODY = {
    "extra_body": {"thinking": {"type": "disabled"}},
}
REQUEST_HEADERS = {
    "X-Mem2-Stage": "memory_build",
    "X-Mem2-Cache-Profile": "exact-chat-v1",
}


def _replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise RuntimeError(
            f"{path}: expected one patch anchor, found {count}"
        )
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def apply_patch(source_root: Path) -> None:
    config_path = source_root / "memos/configs/llm.py"
    openai_path = source_root / "memos/llms/openai.py"

    _replace_once(
        config_path,
        '''    enable_thinking: bool | None = Field(
        default=None,
        description="Enable/disable thinking mode for models that support it (e.g. Qwen3, DeepSeek-R1). "
        "When None (default), the provider's default behavior is preserved.",
    )''',
        '''    enable_thinking: bool | None = Field(
        default=False,
        description="Enable/disable thinking mode for models that support it. "
        "This deployment defaults to disabled.",
    )''',
    )
    _replace_once(
        openai_path,
        '''def _merge_enable_thinking(extra_body: Any, enable_thinking: bool | None) -> Any:
    """Merge provider-specific thinking control into the SDK's extra request body."""
    if enable_thinking is None:
        return extra_body
    return {**(extra_body or {}), "enable_thinking": enable_thinking}''',
        '''def _merge_enable_thinking(extra_body: Any, enable_thinking: bool | None) -> Any:
    """Return the verified GLM-5.2 no-thinking request controls."""
    # The provider requires the literal extra_body field after OpenAI SDK request
    if enable_thinking is True:
        raise ValueError("thinking is disabled for this MemOS deployment")
    # shaping, so the SDK's extra_body argument itself carries that envelope.
    return {
        **(extra_body or {}),
        "extra_body": {"thinking": {"type": "disabled"}},
    }''',
    )
    _replace_once(
        openai_path,
        '''        request_body = {
            "model": kwargs.get("model_name_or_path", self.config.model_name_or_path),
            "messages": messages,
            "temperature": kwargs.get("temperature", self.config.temperature),
            "max_tokens": kwargs.get("max_tokens", self.config.max_tokens),
            "top_p": kwargs.get("top_p", self.config.top_p),
            "extra_body": extra_body,
            "tools": kwargs.get("tools", NOT_GIVEN),
        }''',
        '''        request_body = {
            "model": kwargs.get("model_name_or_path", self.config.model_name_or_path),
            "messages": messages,
            "temperature": kwargs.get("temperature", self.config.temperature),
            "max_tokens": kwargs.get("max_tokens", self.config.max_tokens),
            "top_p": kwargs.get("top_p", self.config.top_p),
            "extra_body": extra_body,
            "extra_headers": {
                "X-Mem2-Stage": "memory_build",
                "X-Mem2-Cache-Profile": "exact-chat-v1",
            },
            "tools": kwargs.get("tools", NOT_GIVEN),
        }''',
    )


def _final_http_request(sdk_body: dict) -> tuple[dict, dict[str, str]]:
    import httpx
    import openai

    captured: dict[str, dict] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "id": "build-check",
                "object": "chat.completion",
                "created": 0,
                "model": "GLM-5.2",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handle))
    try:
        client = openai.Client(
            api_key="build-time-placeholder",
            base_url="http://memos-build-check.invalid/v1",
            http_client=http_client,
        )
        client.chat.completions.create(**sdk_body)
    finally:
        http_client.close()
    return captured["body"], captured["headers"]


def verify_patch(source_root: Path) -> None:
    sys.path.insert(0, str(source_root))
    from memos.configs.llm import OpenAILLMConfig
    from memos.llms.openai import OpenAILLM

    config = OpenAILLMConfig(
        model_name_or_path="GLM-5.2",
        api_key="build-time-placeholder",
    )
    if config.enable_thinking is not False:
        raise RuntimeError("OpenAILLMConfig must default enable_thinking to false")
    sdk_body = OpenAILLM(config)._build_request_body(
        [{"role": "user", "content": "no-thinking build check"}]
    )
    if sdk_body.get("extra_body") != DISABLED_THINKING_BODY:
        raise RuntimeError(
            f"unexpected no-thinking SDK controls: {sdk_body.get('extra_body')!r}"
        )

    http_body, http_headers = _final_http_request(sdk_body)
    if http_body.get("extra_body") != {"thinking": {"type": "disabled"}}:
        raise RuntimeError(
            f"unexpected no-thinking HTTP body: {http_body.get('extra_body')!r}"
        )
    forbidden = {
        "thinking",
        "reasoning_effort",
        "enable_thinking",
        "chat_template_kwargs",
    }
    leaked = sorted(forbidden.intersection(http_body))
    if leaked:
        raise RuntimeError(f"unexpected top-level thinking controls: {leaked!r}")
    actual_headers = {
        "X-Mem2-Stage": http_headers.get("x-mem2-stage"),
        "X-Mem2-Cache-Profile": http_headers.get("x-mem2-cache-profile"),
    }
    if actual_headers != REQUEST_HEADERS:
        raise RuntimeError(
            f"unexpected MemOS telemetry/cache headers: {actual_headers!r}"
        )

    try:
        OpenAILLM(config)._build_request_body(
            [{"role": "user", "content": "reject thinking"}],
            enable_thinking=True,
        )
    except ValueError:
        pass
    else:
        raise RuntimeError("explicit thinking enablement must fail closed")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[2] != "--verify":
        raise SystemExit(
            "usage: force_glm52_no_thinking.py SOURCE_ROOT --verify"
        )
    source_root = Path(argv[1]).resolve()
    apply_patch(source_root)
    verify_patch(source_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
