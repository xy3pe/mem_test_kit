import json
import unittest

from template.gateway.cache_profiles import (
    CacheResponseInvalid,
    prepare_cache_request,
    restore_cached_response,
    validate_and_normalize_response,
)


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
UUID_C = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ROUTE = "http://127.0.0.1:9000/v1/chat/completions"


def request_payload(**overrides):
    payload = {
        "model": "GLM-test",
        "messages": [
            {"role": "system", "content": "Extract memories."},
            {
                "role": "user",
                "content": f"observation_date: 2026-01-01\n[ID: {UUID_A}]\ncontent",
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


def chat_response(source_id=UUID_A, finish_reason="stop", content=None):
    if content is None:
        content = json.dumps(
            [{"content": "candidate", "source_id": source_id}],
            ensure_ascii=False,
        )
    payload = {
        "choices": [
            {
                "message": {"content": content},
                "finish_reason": finish_reason,
            }
        ]
    }
    return json.dumps(payload, ensure_ascii=False).encode()


class CacheProfileTests(unittest.TestCase):
    def identity(self, payload=None):
        return prepare_cache_request(
            "extract-v1",
            body(payload or request_payload()),
            provider_route=ROUTE,
        )

    def test_uuid_labels_do_not_change_key_but_model_semantics_do(self) -> None:
        baseline = self.identity()
        relabeled = self.identity(
            request_payload(
                messages=[
                    {"role": "system", "content": "Extract memories."},
                    {
                        "role": "user",
                        "content": (
                            "observation_date: 2026-01-01\n"
                            f"[ID: {UUID_B}]\ncontent"
                        ),
                    },
                ]
            )
        )
        self.assertEqual(baseline.cache_key, relabeled.cache_key)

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

    def test_system_prompt_change_and_prompt_time_change_miss(self) -> None:
        baseline = self.identity()
        changed_system = self.identity(
            request_payload(
                messages=[
                    {"role": "system", "content": "Changed extraction prompt."},
                    request_payload()["messages"][1],
                ]
            )
        )
        changed_date = self.identity(
            request_payload(
                messages=[
                    {"role": "system", "content": "Extract memories."},
                    {
                        "role": "user",
                        "content": f"observation_date: 2026-01-02\n[ID: {UUID_A}]\ncontent",
                    },
                ]
            )
        )
        self.assertNotEqual(baseline.cache_key, changed_system.cache_key)
        self.assertNotEqual(baseline.cache_key, changed_date.cache_key)
        self.assertEqual(
            baseline.system_context_sha256,
            changed_date.system_context_sha256,
        )

    def test_extra_request_parameter_changes_key(self) -> None:
        baseline = self.identity()
        changed = self.identity(request_payload(response_format={"type": "json_object"}))
        self.assertNotEqual(baseline.cache_key, changed.cache_key)

    def test_provider_route_changes_key(self) -> None:
        baseline = self.identity()
        changed = prepare_cache_request(
            "extract-v1",
            body(request_payload()),
            provider_route="http://127.0.0.1:9001/v1/chat/completions",
        )
        self.assertNotEqual(baseline.cache_key, changed.cache_key)

    def test_valid_response_is_normalized_and_restored(self) -> None:
        identity = self.identity()
        normalized = validate_and_normalize_response(
            identity,
            status_code=200,
            body=chat_response(),
        )
        self.assertIn(b"__MEM2_SOURCE_000001__", normalized)
        restored = restore_cached_response(normalized, identity.normalization)
        self.assertEqual(restored, chat_response())

    def test_unknown_source_and_truncation_are_not_cacheable(self) -> None:
        identity = self.identity()
        with self.assertRaisesRegex(CacheResponseInvalid, "source_id_unknown"):
            validate_and_normalize_response(
                identity,
                status_code=200,
                body=chat_response(source_id=UUID_B),
            )
        with self.assertRaisesRegex(CacheResponseInvalid, "finish_reason_length"):
            validate_and_normalize_response(
                identity,
                status_code=200,
                body=chat_response(finish_reason="length"),
            )

    def test_all_choices_are_validated(self) -> None:
        identity = self.identity()
        response = json.loads(chat_response())
        response["choices"].append(
            {
                "message": {
                    "content": json.dumps(
                        [{"content": "bad", "source_id": UUID_B}]
                    )
                },
                "finish_reason": "stop",
            }
        )
        with self.assertRaisesRegex(CacheResponseInvalid, "source_id_unknown"):
            validate_and_normalize_response(
                identity,
                status_code=200,
                body=body(response),
            )

    def test_source_id_case_does_not_prevent_normalization(self) -> None:
        payload = request_payload(
            messages=[
                {"role": "system", "content": "Extract memories."},
                {"role": "user", "content": f"[ID: {UUID_C}]\ncontent"},
            ]
        )
        identity = self.identity(payload)
        normalized = validate_and_normalize_response(
            identity,
            status_code=200,
            body=chat_response(source_id=UUID_C.upper()),
        )
        self.assertNotIn(UUID_C.upper().encode(), normalized)
        self.assertEqual(
            restore_cached_response(normalized, identity.normalization),
            chat_response(source_id=UUID_C),
        )

    def test_empty_or_non_json_content_is_not_cacheable(self) -> None:
        identity = self.identity()
        for content in ("", "not-json"):
            with self.subTest(content=content):
                with self.assertRaises(CacheResponseInvalid):
                    validate_and_normalize_response(
                        identity,
                        status_code=200,
                        body=chat_response(content=content),
                    )


if __name__ == "__main__":
    unittest.main()
