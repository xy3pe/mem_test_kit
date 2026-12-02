import json
import unittest

from template.gateway.cache_profiles import (
    CacheProfileError,
    CacheResponseInvalid,
    prepare_cache_request,
    validate_cache_response,
)


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def request_payload(**overrides):
    payload = {
        "model": "GLM-test",
        "messages": [
            {"role": "system", "content": "Extract memories."},
            {
                "role": "user",
                "content": "ID 1: User moved to Hangzhou.",
            },
        ],
        "reasoning_effort": "high",
        "temperature": 0.0,
        "top_p": 1.0,
    }
    payload.update(overrides)
    return payload


def body(payload):
    return json.dumps(payload, ensure_ascii=False).encode()


def chat_response(content="plain answer", finish_reason="stop"):
    payload = {
        "choices": [
            {
                "message": {"content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"total_tokens": 7},
    }
    return body(payload)


class CacheProfileTests(unittest.TestCase):
    def identity(self, payload=None):
        value = payload or request_payload()
        return prepare_cache_request(
            "exact-chat-v1",
            body(value),
            canonical_model_id=str(value["model"]),
        )

    def test_legacy_uuid_profiles_are_rejected_fail_closed(self) -> None:
        for profile_id in (
            "extract-v1",
            "schema-extract-v1",
            "dedup-single-v1",
            "dedup-batch-v1",
            "unknown-v1",
        ):
            with self.subTest(profile_id=profile_id):
                with self.assertRaisesRegex(CacheProfileError, "unknown cache profile"):
                    prepare_cache_request(
                        profile_id,
                        body(request_payload()),
                        canonical_model_id="GLM-test",
                    )

    def test_provider_model_aliases_can_share_cache_identity(self) -> None:
        first = prepare_cache_request(
            "exact-chat-v1",
            body(request_payload(model="vendor-a/qwen3.8-max")),
            canonical_model_id="qwen3.8-max",
        )
        second = prepare_cache_request(
            "exact-chat-v1",
            body(request_payload(model="Qwen3.8-Max")),
            canonical_model_id="qwen3.8-max",
        )
        self.assertEqual(first.cache_key, second.cache_key)
        self.assertEqual(first.canonical_payload["model"], "qwen3.8-max")
        self.assertEqual(first.source_count, 0)

    def test_literal_uuid_in_user_content_is_not_normalized_and_changes_key(self) -> None:
        first = self.identity(
            request_payload(
                messages=[
                    {"role": "system", "content": "Extract memories."},
                    {"role": "user", "content": f"[ID: {UUID_A}]\ncontent"},
                ]
            )
        )
        second = self.identity(
            request_payload(
                messages=[
                    {"role": "system", "content": "Extract memories."},
                    {"role": "user", "content": f"[ID: {UUID_B}]\ncontent"},
                ]
            )
        )
        self.assertEqual(first.source_count, 0)
        self.assertEqual(
            first.canonical_payload["messages"][1]["content"],
            f"[ID: {UUID_A}]\ncontent",
        )
        self.assertNotEqual(first.cache_key, second.cache_key)

    def test_model_semantics_change_cache_key(self) -> None:
        baseline = self.identity()
        for field, value in (
            ("model", "other-model"),
            ("reasoning_effort", "low"),
            ("temperature", 0.5),
            ("max_tokens", 4096),
            ("top_p", 0.5),
        ):
            with self.subTest(field=field):
                changed = self.identity(request_payload(**{field: value}))
                self.assertNotEqual(baseline.cache_key, changed.cache_key)

    def test_validate_cache_response_returns_bytes_untouched(self) -> None:
        identity = self.identity()
        raw = chat_response(
            content=json.dumps([{"content": "User moved", "source_id": "1"}])
        )
        validated = validate_cache_response(identity, status_code=200, body=raw)
        self.assertEqual(validated, raw)

    def test_validate_cache_response_rejects_invalid_responses(self) -> None:
        identity = self.identity()
        cases = (
            ("upstream_status_not_success", 500, chat_response()),
            ("response_body_not_json", 200, b"not-json"),
            ("response_body_not_object", 200, b"[]"),
            ("response_choices_missing", 200, body({"choices": []})),
            ("response_finish_reason_length", 200, chat_response(finish_reason="length")),
            ("response_finish_reason_length", 200, chat_response(finish_reason="LENGTH")),
            (
                "response_finish_reason_content_filter",
                200,
                chat_response(finish_reason="content_filter"),
            ),
            ("response_message_missing", 200, body({"choices": [{"finish_reason": "stop"}]})),
            (
                "response_message_missing",
                200,
                body({"choices": [{"message": None, "finish_reason": "stop"}]}),
            ),
            ("response_content_empty", 200, chat_response(content="   ")),
            (
                "response_content_empty",
                200,
                body(
                    {
                        "choices": [
                            {
                                "message": {"content": "", "reasoning_content": "thinking"},
                                "finish_reason": "stop",
                            }
                        ]
                    }
                ),
            ),
            (
                "response_content_empty",
                200,
                body({"choices": [{"message": {"content": None}, "finish_reason": "stop"}]}),
            ),
            (
                "response_finish_reason_length",
                200,
                body(
                    {
                        "choices": [
                            {"message": {"content": "ok"}, "finish_reason": "stop"},
                            {"message": {"content": "cut"}, "finish_reason": "length"},
                        ]
                    }
                ),
            ),
        )
        for expected_reason, status_code, raw in cases:
            with self.subTest(expected_reason=expected_reason):
                with self.assertRaises(CacheResponseInvalid) as raised:
                    validate_cache_response(identity, status_code=status_code, body=raw)
                self.assertEqual(raised.exception.reason, expected_reason)


if __name__ == "__main__":
    unittest.main()
