"""Unit tests for public LLM relay config, headers, routing, and audit sanitization."""

from __future__ import annotations

import json
import unittest
from typing import Any

from mem_eval_gateway.public_relay import (
    RelayAuditContext,
    RelayConfigError,
    build_audit_record,
    build_forward_headers,
    parse_relay_config,
    relay_target_url,
)


def relay_config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "revision": 1,
        "upstream_base_url": "https://provider.example/v1",
        "max_upstream_concurrency": 20,
        "request_timeout_seconds": 600,
        "max_body_bytes": 20971520,
    }


class PublicRelayConfigTests(unittest.TestCase):
    def test_strict_config_requires_only_caller_key_passthrough_fields(self) -> None:
        parsed = parse_relay_config(relay_config())
        self.assertEqual(parsed.upstream_base_url, "https://provider.example/v1")
        self.assertEqual(parsed.max_upstream_concurrency, 20)

        with self.assertRaises(RelayConfigError):
            parse_relay_config({**relay_config(), "credentials": []})
        with self.assertRaises(RelayConfigError):
            parse_relay_config({**relay_config(), "local_tokens": ["secret"]})

    def test_config_rejects_invalid_identity_and_upstream_urls(self) -> None:
        invalid_values = (
            {"revision": 0},
            {"revision": True},
            {"upstream_base_url": "https://user:secret@provider.example/v1"},
            {"upstream_base_url": "https://provider.example/v1?secret=1"},
            {"upstream_base_url": "https://provider.example/not-v1"},
            {"max_upstream_concurrency": 0},
            {"request_timeout_seconds": 0},
            {"max_body_bytes": 0},
        )
        for change in invalid_values:
            with self.subTest(change=change), self.assertRaises(RelayConfigError):
                parse_relay_config({**relay_config(), **change})

    def test_target_url_is_derived_from_fixed_base_and_preserves_models_query(self) -> None:
        config = parse_relay_config(
            {**relay_config(), "upstream_base_url": "https://provider.example/v1/"}
        )
        self.assertEqual(
            relay_target_url(config, "/v1/models", "limit=1000"),
            "https://provider.example/v1/models?limit=1000",
        )
        self.assertEqual(
            relay_target_url(config, "/v1/chat/completions"),
            "https://provider.example/v1/chat/completions",
        )

    def test_forward_headers_preserve_authorization_and_drop_untrusted_headers(self) -> None:
        headers = build_forward_headers(
            {
                "Authorization": "Bearer caller-key",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "User-Agent": "relay-test",
                "Cookie": "session=secret",
                "X-MemEval-Cache-Profile": "extract-v1",
            }
        )
        self.assertEqual(headers["Authorization"], "Bearer caller-key")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Accept"], "text/event-stream")
        self.assertEqual(headers["User-Agent"], "relay-test")
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("X-MemEval-Cache-Profile", headers)

    def test_audit_never_contains_authorization_value_or_digest(self) -> None:
        config = parse_relay_config(relay_config())
        record = build_audit_record(
            config,
            RelayAuditContext(
                route="/v1/chat/completions",
                status=200,
                headers={"Authorization": "Bearer caller-secret"},
                admission_wait_ms=1.5,
                upstream_elapsed_ms=10.5,
                stream_complete=True,
                error=None,
            ),
        )
        serialized = json.dumps(record)
        self.assertTrue(record["has_authorization"])
        self.assertNotIn("caller-secret", serialized)
        self.assertEqual(
            set(record),
            {
                "timestamp",
                "revision",
                "route",
                "status",
                "has_authorization",
                "admission_wait_ms",
                "upstream_elapsed_ms",
                "stream_complete",
                "error",
            },
        )


if __name__ == "__main__":
    unittest.main()
