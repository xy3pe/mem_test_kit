import json
import unittest

from template.evaluation.model_access.source_id_normalization import (
    normalize_source_id_messages,
)


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
PLACEHOLDER_A = "__MEM2_SOURCE_000001__"
PLACEHOLDER_B = "__MEM2_SOURCE_000002__"


class SourceIdNormalizationTests(unittest.TestCase):
    def test_user_markers_are_stable_and_system_markers_are_unchanged(self) -> None:
        messages, mapping = normalize_source_id_messages(
            (
                {
                    "role": "system",
                    "content": f"[ID: {UUID_B}] is only an example",
                },
                {
                    "role": "user",
                    "content": (
                        f"[ID: {UUID_A}]\nfirst\n"
                        f"[ID: {UUID_B}]\nsecond\n"
                        f"[ID: {UUID_A.upper()}]\nthird"
                    ),
                },
            )
        )

        self.assertEqual(mapping.source_count, 2)
        self.assertIn(UUID_B, messages[0]["content"])
        self.assertNotIn(UUID_A, messages[1]["content"])
        self.assertNotIn(UUID_B, messages[1]["content"])
        self.assertEqual(messages[1]["content"].count(PLACEHOLDER_A), 2)
        self.assertIn(PLACEHOLDER_B, messages[1]["content"])

    def test_response_source_ids_restore_to_current_request_values(self) -> None:
        _, mapping = normalize_source_id_messages(
            ({"role": "user", "content": f"[ID: {UUID_A}]\nmemory"},)
        )
        content = json.dumps(
            [
                {
                    "content": "candidate",
                    "source_id": PLACEHOLDER_A,
                    "confidence": 1.0,
                }
            ]
        )

        self.assertEqual(mapping.response_issue(content), "")
        self.assertIn(UUID_A, mapping.restore(content))
        self.assertNotIn(PLACEHOLDER_A, mapping.restore(content))

    def test_invalid_extraction_item_shape_is_a_protocol_issue(self) -> None:
        _, mapping = normalize_source_id_messages(
            ({"role": "user", "content": f"[ID: {UUID_A}]\nmemory"},)
        )
        self.assertEqual(mapping.response_issue("[1, 2, 3]"), "item_not_object")
        self.assertEqual(
            mapping.response_issue(
                json.dumps(
                    [
                        {
                            "content": "candidate",
                            "source_id": PLACEHOLDER_A,
                        }
                    ]
                )
            ),
            "confidence_missing",
        )

    def test_extraction_item_fields_are_validated(self) -> None:
        _, mapping = normalize_source_id_messages(
            ({"role": "user", "content": f"[ID: {UUID_A}]\nmemory"},)
        )
        base = {
            "content": "candidate",
            "source_id": PLACEHOLDER_A,
            "confidence": "1.0",
        }
        cases = (
            ({**base, "source_id": ""}, "source_id_missing"),
            ({**base, "confidence": "not-a-number"}, "confidence_invalid"),
            ({**base, "confidence": 1.1}, "confidence_invalid"),
            ({**base, "evidence": ["bad"]}, "evidence_invalid"),
        )
        for item, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(
                    mapping.response_issue(json.dumps([item])), expected
                )
        self.assertEqual(mapping.response_issue(json.dumps([base])), "")

    def test_unknown_source_id_is_a_protocol_issue(self) -> None:
        _, mapping = normalize_source_id_messages(
            ({"role": "user", "content": f"[ID: {UUID_A}]\nmemory"},)
        )
        content = json.dumps(
            [
                {
                    "content": "candidate",
                    "source_id": "__MEM2_SOURCE_999999__",
                    "confidence": 1.0,
                }
            ]
        )
        self.assertEqual(mapping.response_issue(content), "source_id_not_in_request")

    def test_original_uuid_is_accepted_for_schema_extract_responses(self) -> None:
        _, mapping = normalize_source_id_messages(
            ({"role": "user", "content": f"[ID: {UUID_A}]\nmemory"},)
        )
        content = json.dumps(
            {
                "entities": [
                    {
                        "properties": [
                            {"value": "x", "source_unit_ids": [UUID_A]}
                        ]
                    }
                ]
            }
        )
        self.assertEqual(mapping.response_issue(content), "")


if __name__ == "__main__":
    unittest.main()
