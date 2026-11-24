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
UUID_D = "44444444-4444-4444-8444-444444444444"
UUID_E = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
UUID_F = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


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


SCHEMA_CACHE_PROFILE = "schema-extract-v1"


def schema_request_payload(source_id=UUID_A):
    return {
        "model": "GLM-test",
        "messages": [
            {
                "role": "system",
                "content": "Extract schema properties and return source_unit_ids.",
            },
            {
                "role": "user",
                "content": (
                    "[message_index=0]\n"
                    f"[unit_id={source_id}]\n"
                    "Mia moved from Beijing to Hangzhou."
                ),
            },
        ],
        "temperature": 0.0,
    }


def schema_chat_response(source_id=UUID_A):
    content = json.dumps(
        {
            "entities": [
                {
                    "name": "Mia",
                    "properties": [
                        {
                            "property_name": "location_event",
                            "value": "Mia moved from Beijing to Hangzhou.",
                            "source_unit_ids": [source_id],
                        }
                    ],
                }
            ]
        },
        ensure_ascii=False,
    )
    return body(
        {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": "stop",
                }
            ]
        }
    )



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


def dedup_batch_payload(
    *,
    candidate_id=UUID_A,
    existing_id=UUID_B,
    content="Alice likes green tea.",
    existing_content="Alice likes tea.",
    similarity="0.840",
    tier="episodic",
    system_prompt="Return dedup decisions as JSON.",
    model="GLM-test",
    reasoning_effort="high",
    temperature=0.0,
    max_tokens=1024,
):
    user_content = (
        f"[{candidate_id}]: {content}\n"
        f"  e|{existing_id}|{similarity}: {existing_content}"
    )
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "reasoning_effort": reasoning_effort,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }


def dedup_single_payload(
    *,
    candidate_id=UUID_A,
    existing_id=UUID_B,
    content="Alice likes green tea.",
    existing_content="Alice likes tea.",
    similarity="0.840",
    tier="episodic",
):
    user_content = (
        "Candidate memory to check:\n"
        f"[Memory ID: {candidate_id}]\n"
        f"Content: {content}\n"
        f"Tier: {tier}\n\n"
        "Existing similar memories:\n"
        f"[Memory ID: {existing_id}]\n"
        f"Content: {existing_content}\n"
        f"Tier: {tier}\n"
        f"Similarity: {similarity}"
    )
    return {
        "model": "GLM-test",
        "messages": [
            {"role": "system", "content": "Return one dedup decision as JSON."},
            {"role": "user", "content": user_content},
        ],
        "reasoning_effort": "high",
        "temperature": 0.0,
        "max_tokens": 256,
    }


class CacheProfileTests(unittest.TestCase):
    def identity(self, payload=None):
        value = payload or request_payload()
        return prepare_cache_request(
            "extract-v1",
            body(value),
            canonical_model_id=str(value["model"]),
        )

    def test_provider_model_aliases_can_share_cache_identity(self) -> None:
        first = prepare_cache_request(
            "extract-v1",
            body(request_payload(model="vendor-a/qwen3.8-max")),
            canonical_model_id="qwen3.8-max",
        )
        second = prepare_cache_request(
            "extract-v1",
            body(request_payload(model="Qwen3.8-Max")),
            canonical_model_id="qwen3.8-max",
        )
        self.assertEqual(first.cache_key, second.cache_key)
        self.assertEqual(first.canonical_payload["model"], "qwen3.8-max")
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

    def test_exact_chat_profile_caches_plain_text_without_normalization(self) -> None:
        payload = {
            "model": "GLM-5.2",
            "messages": [{"role": "user", "content": "Return a short answer."}],
            "temperature": 0.0,
        }
        identity = prepare_cache_request(
            "exact-chat-v1",
            body(payload),
            canonical_model_id="GLM-5.2",
        )
        response = body(
            {
                "choices": [
                    {
                        "message": {"content": "plain answer"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"total_tokens": 7},
            }
        )

        self.assertEqual(identity.source_count, 0)
        self.assertEqual(
            validate_and_normalize_response(
                identity,
                status_code=200,
                body=response,
            ),
            response,
        )
        changed = prepare_cache_request(
            "exact-chat-v1",
            body({**payload, "temperature": 0.2}),
            canonical_model_id="GLM-5.2",
        )
        self.assertNotEqual(identity.cache_key, changed.cache_key)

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

    def test_canonical_model_changes_key(self) -> None:
        baseline = self.identity()
        changed = prepare_cache_request(
            "extract-v1",
            body(request_payload()),
            canonical_model_id="other-model",
        )
        self.assertNotEqual(baseline.cache_key, changed.cache_key)

    def test_schema_profile_reuses_response_across_source_uuid_relabeling(self) -> None:
        first = prepare_cache_request(
            SCHEMA_CACHE_PROFILE,
            body(schema_request_payload(UUID_A)),
            canonical_model_id="GLM-test",
        )
        second = prepare_cache_request(
            SCHEMA_CACHE_PROFILE,
            body(schema_request_payload(UUID_B)),
            canonical_model_id="GLM-test",
        )

        self.assertEqual(first.cache_key, second.cache_key)
        self.assertIn(
            "[unit_id=__MEM2_SOURCE_000001__]",
            first.canonical_payload["messages"][1]["content"],
        )
        normalized = validate_and_normalize_response(
            first,
            status_code=200,
            body=schema_chat_response(UUID_A),
        )
        self.assertIn(b"__MEM2_SOURCE_000001__", normalized)
        self.assertEqual(
            restore_cached_response(normalized, second.normalization),
            schema_chat_response(UUID_B),
        )

    def test_schema_profile_requires_a_structural_unit_id(self) -> None:
        with self.assertRaisesRegex(
            ValueError, "requires at least 1 structural UUID markers"
        ):
            prepare_cache_request(
                SCHEMA_CACHE_PROFILE,
                body(request_payload()),
                canonical_model_id="GLM-test",
            )

    def test_schema_profile_does_not_normalize_embedded_marker_text(self) -> None:
        first_payload = schema_request_payload(UUID_A)
        first_payload["messages"][1]["content"] += (
            f"\nquoted [unit_id={UUID_B}]"
        )
        second_payload = schema_request_payload(UUID_A)
        second_payload["messages"][1]["content"] += (
            f"\nquoted [unit_id={UUID_C}]"
        )

        first = prepare_cache_request(
            SCHEMA_CACHE_PROFILE,
            body(first_payload),
            canonical_model_id="GLM-test",
        )
        second = prepare_cache_request(
            SCHEMA_CACHE_PROFILE,
            body(second_payload),
            canonical_model_id="GLM-test",
        )

        self.assertNotEqual(first.cache_key, second.cache_key)
        self.assertIn(
            f"quoted [unit_id={UUID_B}]",
            first.canonical_payload["messages"][1]["content"],
        )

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

    def dedup_identity(self, profile: str, payload: dict[str, object]):
        return prepare_cache_request(
            profile,
            body(payload),
            canonical_model_id=str(payload["model"]),
        )

    def test_dedup_batch_normalizes_only_structural_ids_and_restores_current_ids(self) -> None:
        first = self.dedup_identity(
            "dedup-batch-v1",
            dedup_batch_payload(candidate_id=UUID_A, existing_id=UUID_B),
        )
        second = self.dedup_identity(
            "dedup-batch-v1",
            dedup_batch_payload(candidate_id=UUID_D, existing_id=UUID_E),
        )
        self.assertEqual(first.cache_key, second.cache_key)
        self.assertNotIn(UUID_A, first.canonical_payload["messages"][1]["content"])
        self.assertNotIn(UUID_B, first.canonical_payload["messages"][1]["content"])
        self.assertIn("Alice likes green tea.", first.canonical_payload["messages"][1]["content"])
        self.assertIn("|0.840: Alice likes tea.", first.canonical_payload["messages"][1]["content"])

        content = json.dumps(
            [{"candidate_id": UUID_A, "decision": "update", "reason": "adds tea preference"}]
        )
        normalized = validate_and_normalize_response(
            first,
            status_code=200,
            body=chat_response(content=content),
        )
        self.assertNotIn(UUID_A.encode(), normalized)
        restored = restore_cached_response(normalized, second.normalization)
        self.assertIn(UUID_D.encode(), restored)
        self.assertNotIn(UUID_A.encode(), restored)

    def test_dedup_batch_accepts_all_real_decisions(self) -> None:
        identity = self.dedup_identity(
            "dedup-batch-v1",
            dedup_batch_payload(),
        )
        for decision in ("add", "update", "supersede", "noop"):
            with self.subTest(decision=decision):
                content = json.dumps(
                    [{"candidate_id": UUID_A, "decision": decision, "reason": "real"}]
                )
                normalized = validate_and_normalize_response(
                    identity,
                    status_code=200,
                    body=chat_response(content=content),
                )
                self.assertIn(decision.encode(), normalized)

    def test_dedup_batch_semantic_changes_miss(self) -> None:
        baseline = self.dedup_identity(
            "dedup-batch-v1",
            dedup_batch_payload(),
        )
        changes = {
            "candidate_id": {"candidate_id": UUID_D, "existing_id": UUID_E},
            "content": {"content": "Alice prefers jasmine tea."},
            "existing_content": {"existing_content": "Alice drinks coffee."},
            "similarity": {"similarity": "0.841"},
            "system_prompt": {"system_prompt": "Changed dedup prompt."},
            "model": {"model": "other-model"},
            "reasoning_effort": {"reasoning_effort": "low"},
            "temperature": {"temperature": 0.5},
            "max_tokens": {"max_tokens": 2048},
        }
        for name, kwargs in changes.items():
            with self.subTest(field=name):
                changed = self.dedup_identity(
                    "dedup-batch-v1",
                    dedup_batch_payload(**kwargs),
                )
                if name == "candidate_id":
                    self.assertEqual(baseline.cache_key, changed.cache_key)
                else:
                    self.assertNotEqual(baseline.cache_key, changed.cache_key)

    def test_dedup_single_normalizes_memory_ids_and_accepts_real_update(self) -> None:
        first = self.dedup_identity(
            "dedup-single-v1",
            dedup_single_payload(candidate_id=UUID_A, existing_id=UUID_B),
        )
        second = self.dedup_identity(
            "dedup-single-v1",
            dedup_single_payload(candidate_id=UUID_D, existing_id=UUID_E),
        )
        self.assertEqual(first.cache_key, second.cache_key)
        for kwargs in (
            {"content": "Alice prefers jasmine tea."},
            {"similarity": "0.841"},
            {"tier": "semantic"},
        ):
            changed = self.dedup_identity(
                "dedup-single-v1",
                dedup_single_payload(candidate_id=UUID_A, existing_id=UUID_B, **kwargs),
            )
            self.assertNotEqual(first.cache_key, changed.cache_key)
        content = json.dumps({"decision": "update", "reason": "adds detail"})
        normalized = validate_and_normalize_response(
            first,
            status_code=200,
            body=chat_response(content=content),
        )
        self.assertEqual(restore_cached_response(normalized, second.normalization), chat_response(content=content))

    def test_dedup_invalid_protocol_is_not_cacheable(self) -> None:
        batch = self.dedup_identity(
            "dedup-batch-v1",
            dedup_batch_payload(),
        )
        single = self.dedup_identity(
            "dedup-single-v1",
            dedup_single_payload(),
        )
        batch_with_letter_candidate = self.dedup_identity(
            "dedup-batch-v1",
            dedup_batch_payload(candidate_id=UUID_C),
        )
        cases = (
            (batch, "{}", "dedup_batch_not_array"),
            (batch, "[]", "dedup_batch_empty"),
            (
                batch,
                json.dumps([{"candidate_id": UUID_F, "decision": "add"}]),
                "candidate_id_unknown",
            ),
            (
                batch,
                json.dumps([{"candidate_id": UUID_B, "decision": "add"}]),
                "candidate_id_unknown",
            ),
            (
                batch_with_letter_candidate,
                json.dumps(
                    [
                        {"candidate_id": UUID_C.upper(), "decision": "add"},
                    ]
                ),
                "candidate_id_unknown",
            ),
            (
                batch,
                json.dumps(
                    [
                        {"candidate_id": UUID_A, "decision": "add"},
                        {"candidate_id": UUID_A, "decision": "noop"},
                    ]
                ),
                "candidate_id_duplicate",
            ),
            (
                batch,
                json.dumps([{"candidate_id": "not-a-uuid", "decision": "add"}]),
                "candidate_id_invalid",
            ),
            (batch, json.dumps([{"candidate_id": UUID_A, "decision": "merge"}]), "decision_invalid"),
            (single, "[]", "dedup_single_not_object"),
            (single, json.dumps({"decision": "merge"}), "decision_invalid"),
        )
        for identity, content, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(CacheResponseInvalid, reason):
                    validate_and_normalize_response(
                        identity,
                        status_code=200,
                        body=chat_response(content=content),
                    )

    def test_dedup_payload_without_structural_id_fails_closed(self) -> None:
        payload = dedup_batch_payload()
        payload["messages"][1]["content"] = "candidate without protocol metadata"
        with self.assertRaisesRegex(ValueError, "structural UUID markers"):
            self.dedup_identity("dedup-batch-v1", payload)


if __name__ == "__main__":
    unittest.main()
