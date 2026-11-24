from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from template.gateway.cache_profiles import (
    prepare_cache_request,
    restore_cached_response,
    validate_and_normalize_response,
)
from template.gateway.response_cache import ResponseCacheStore


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
SYSTEM_EXAMPLE_UUID = "99999999-9999-4999-8999-999999999999"


def locomo_payload(
    source_id: str = UUID_A,
    *,
    date: str = "2023-05-08",
    content: str = "[user]: I moved to Hangzhou.",
    model: str = "glm-5.3",
    system_uuid: str = SYSTEM_EXAMPLE_UUID,
    reasoning_effort: str = "low",
    temperature: float = 0.0,
    max_tokens: int = 8192,
    recent_context: str = "",
    related_memories: str = "",
) -> bytes:
    user_content = (
        f"observation_date: {date}\n"
        "(Use this as the reference point to resolve relative time expressions.)\n\n"
        "---\n"
        f"[ID: {source_id}]\n"
        f"{content}\n"
        "---"
    )
    if recent_context:
        user_content += (
            "\n## Recent conversation context "
            "(for coreference / pronoun resolution only):\n"
            f"- {recent_context}"
        )
    if related_memories:
        user_content += (
            "\n## Existing related memories "
            "(already-known facts - do NOT duplicate):\n"
            f"- {related_memories}"
        )
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Extract durable memories. Return JSON. Example: "
                    f"[ID: {system_uuid}]."
                ),
            },
            {
                "role": "user",
                "content": user_content,
            },
        ],
        "reasoning_effort": reasoning_effort,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    return json.dumps(payload, ensure_ascii=False).encode()


def locomo_response(source_id: str = UUID_A) -> bytes:
    content = json.dumps(
        [
            {
                "content": "user moved to Hangzhou",
                "source_id": source_id,
                "confidence": 0.95,
                "tier": "semantic",
                "tags": ["location"],
            }
        ],
        ensure_ascii=False,
    )
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        },
        ensure_ascii=False,
    ).encode()


class LoCoMoCacheFixtureTests(unittest.TestCase):
    def identity(self, body: bytes):
        model = str(json.loads(body)["model"])
        return prepare_cache_request(
            "extract-v1",
            body,
            canonical_model_id=model,
        )

    def test_actual_extraction_shape_validates_and_rebinds_source_id(self) -> None:
        first = self.identity(locomo_payload(UUID_A))
        second = self.identity(locomo_payload(UUID_B))

        self.assertEqual(first.cache_key, second.cache_key)
        self.assertEqual(first.source_count, 1)
        self.assertEqual(second.source_count, 1)
        normalized = validate_and_normalize_response(
            first,
            status_code=200,
            body=locomo_response(UUID_A),
        )
        restored = restore_cached_response(normalized, second.normalization)
        self.assertIn(UUID_B.encode(), restored)
        self.assertNotIn(UUID_A.encode(), restored)

    def test_system_prompt_example_uuid_does_not_participate_in_normalization(self) -> None:
        first = self.identity(locomo_payload(system_uuid=SYSTEM_EXAMPLE_UUID))
        second = self.identity(locomo_payload(system_uuid=UUID_B))

        self.assertNotEqual(first.cache_key, second.cache_key)
        self.assertEqual(first.source_count, 1)
        self.assertEqual(second.source_count, 1)

    def test_date_context_and_generation_semantics_each_miss(self) -> None:
        baseline = self.identity(locomo_payload())
        variants = (
            locomo_payload(date="2023-05-09"),
            locomo_payload(content="[assistant]: I moved to Hangzhou."),
            locomo_payload(model="glm-5.3-low"),
            locomo_payload(reasoning_effort="medium"),
            locomo_payload(temperature=0.1),
            locomo_payload(max_tokens=4096),
            locomo_payload(recent_context="We were discussing relocation."),
            locomo_payload(related_memories="User lives in Shanghai."),
        )

        for body in variants:
            with self.subTest(body=body):
                self.assertNotEqual(baseline.cache_key, self.identity(body).cache_key)

    def test_sqlite_cache_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cache.sqlite3"
            first = self.identity(locomo_payload(UUID_A))
            normalized = validate_and_normalize_response(
                first,
                status_code=200,
                body=locomo_response(UUID_A),
            )
            store = ResponseCacheStore(path)
            self.assertIsNone(store.lookup(first.cache_key, expected_source_count=1))
            self.assertTrue(store.enqueue(first, normalized))
            store.close()

            second = self.identity(locomo_payload(UUID_B))
            reopened = ResponseCacheStore(path)
            try:
                cached = reopened.lookup(second.cache_key, expected_source_count=1)
                self.assertIsNotNone(cached)
                restored = restore_cached_response(cached.body, second.normalization)
                self.assertIn(UUID_B.encode(), restored)
            finally:
                reopened.close()


if __name__ == "__main__":
    unittest.main()
