import unittest
import re

from template.gateway.uuid_normalization import (
    UUIDMarkerPattern,
    UUID_VALUE,
    canonical_uuid,
    normalize_messages,
    replace_response_source_ids,
)


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
UUID_SYSTEM_EXAMPLE = "33333333-3333-4333-8333-333333333333"
UUID_LITERAL = "44444444-4444-4444-8444-444444444444"


class UUIDNormalizationTests(unittest.TestCase):
    def test_only_user_structural_markers_are_normalized(self) -> None:
        messages = [
            {
                "role": "system",
                "content": f"Example only: [ID: {UUID_SYSTEM_EXAMPLE}]",
            },
            {
                "role": "user",
                "content": (
                    f"free text {UUID_A} stays\n"
                    f"---\n[ID: {UUID_A}]\ncontent a\n---\n"
                    f"---\n[ID: {UUID_B}]\ncontent b\n---"
                ),
            },
        ]

        normalized, mapping = normalize_messages(messages, roles=("user",))

        self.assertIn(f"free text {UUID_A} stays", normalized[1]["content"])
        self.assertIn("[ID: __MEM2_SOURCE_000001__]", normalized[1]["content"])
        self.assertIn("[ID: __MEM2_SOURCE_000002__]", normalized[1]["content"])
        self.assertIn(f"[ID: {UUID_SYSTEM_EXAMPLE}]", normalized[0]["content"])
        self.assertEqual(mapping.source_count, 2)

    def test_repeated_uuid_reuses_same_placeholder(self) -> None:
        messages = [
            {
                "role": "user",
                "content": f"[ID: {UUID_A}]\na\n[ID: {UUID_A}]\nb",
            }
        ]

        normalized, mapping = normalize_messages(messages, roles=("user",))

        self.assertEqual(normalized[0]["content"].count("__MEM2_SOURCE_000001__"), 2)
        self.assertEqual(mapping.source_count, 1)
        self.assertNotIn("__MEM2_SOURCE_000002__", normalized[0]["content"])

    def test_profile_declared_structural_markers_preserve_content_uuids(self) -> None:
        messages = [
            {
                "role": "user",
                "content": (
                    f"[{UUID_A}]: free text keeps {UUID_LITERAL}\n"
                    f"  e|{UUID_B}|0.840: existing"
                ),
            }
        ]
        patterns = (
            UUIDMarkerPattern(
                re.compile(rf"(?m)^\[(?P<id>{UUID_VALUE})\](?=:)"),
                "[{placeholder}]",
            ),
            UUIDMarkerPattern(
                re.compile(rf"(?m)^  e\|(?P<id>{UUID_VALUE})(?=\|)"),
                "  e|{placeholder}",
            ),
        )

        normalized, mapping = normalize_messages(
            messages, roles=("user",), marker_patterns=patterns
        )
        content = normalized[0]["content"]
        self.assertIn("[__MEM2_SOURCE_000001__]:", content)
        self.assertIn("  e|__MEM2_SOURCE_000002__|0.840:", content)
        self.assertIn(f"free text keeps {UUID_LITERAL}", content)
        self.assertEqual(mapping.source_count, 2)

    def test_response_source_ids_can_be_moved_to_placeholders_and_restored(self) -> None:
        messages = [
            {
                "role": "user",
                "content": f"[ID: {UUID_A}]\na\n[ID: {UUID_B}]\nb",
            }
        ]
        _, mapping = normalize_messages(messages, roles=("user",))
        body = (
            '{"choices":[{"message":{"content":'
            f'"\\\"source_id\\\":\\\"{UUID_B}\\\"}}"'
            "}]}"
        ).encode()

        normalized = replace_response_source_ids(body, mapping)
        self.assertIn(b"__MEM2_SOURCE_000002__", normalized)
        self.assertNotIn(UUID_B.encode(), normalized)
        self.assertIn(UUID_B.encode(), mapping.restore_bytes(normalized))

    def test_invalid_marker_uuid_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            canonical_uuid("not-a-uuid")


if __name__ == "__main__":
    unittest.main()
