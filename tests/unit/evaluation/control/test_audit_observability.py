from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from template.evaluation.control.audit_observability import (
    aggregate_audit_observability,
    parse_audit_timestamp,
)


class AuditObservabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.result = Path(self.temporary.name)
        self.runtime = self.result / "runtime"
        self.runtime.mkdir(parents=True)
        self.now = 1_793_096_000.0

    def write_jsonl(self, path: Path, rows: list[object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                (
                    line
                    if isinstance(line, str)
                    else json.dumps(line, ensure_ascii=False)
                )
                + "\n"
                for line in rows
            ),
            encoding="utf-8",
        )

    def test_parse_audit_timestamp_accepts_iso_numeric_and_milliseconds(self) -> None:
        self.assertEqual(
            parse_audit_timestamp("2026-10-27T10:00:00+00:00"),
            1_793_095_200.0,
        )
        self.assertEqual(parse_audit_timestamp("2026-10-27T10:00:00Z"), 1_793_095_200.0)
        self.assertEqual(parse_audit_timestamp(100), 100)
        self.assertEqual(
            parse_audit_timestamp(100_000_000_100),
            100_000_000.1,
        )
        self.assertIsNone(parse_audit_timestamp("not-a-time"))
        self.assertIsNone(parse_audit_timestamp(True))

    def test_aggregates_current_attempt_audit_and_gateway_events(self) -> None:
        first = self.result / "samples/s001/attempt1/api_audit.jsonl"
        second = self.result / "samples/s002/attempt1/api_audit.jsonl"
        self.write_jsonl(
            first,
            [
                {
                    "timestamp": "2026-10-27T10:00:00+00:00",
                    "event": "model_call_attempt",
                    "category": "dedup.batch",
                    "stage": "dedup.batch",
                    "status": "success",
                    "logical_request_id": "logical-1",
                    "correlation_id": "logical-1",
                    "business_attempt_id": "business-1",
                    "cache_status": "hit",
                },
                {
                    "timestamp": "2026-10-27T10:01:00+00:00",
                    "event": "protocol_failure",
                    "status": "parse_failure",
                    "category": "dedup.batch",
                    "stage": "dedup.batch",
                    "correlation_id": "logical-1",
                },
                "{malformed",
            ],
        )
        self.write_jsonl(
            second,
            [
                {
                    "timestamp": "2026-10-27T10:02:00+00:00",
                    "event": "model_call_attempt",
                    "category": "answer",
                    "stage": "answer",
                    "status": "error",
                    "logical_request_id": "logical-2",
                    "correlation_id": "logical-2",
                    "business_attempt_id": "business-2",
                    "cache_status": "miss",
                },
                {
                    "timestamp": "2026-10-26T10:00:00+00:00",
                    "event": "model_call_attempt",
                    "category": "answer",
                    "stage": "answer",
                    "status": "success",
                    "logical_request_id": "old-logical",
                    "correlation_id": "old-logical",
                    "business_attempt_id": "old-business",
                    "cache_status": "bypass",
                },
            ],
        )
        self.write_jsonl(
            self.runtime / "llm_gateway_audit.jsonl",
            [
                {
                    "timestamp": 1_793_095_300,
                    "event": "proxy_request",
                    "status": 200,
                },
                {
                    "timestamp": 1_793_095_301,
                    "event": "proxy_request",
                    "status": 429,
                },
                {
                    "timestamp": 1_793_095_302,
                    "event": "proxy_cache_hit",
                    "status": 200,
                },
                {
                    "timestamp": 1_793_095_303,
                    "event": "proxy_error",
                    "status": 503,
                },
                {
                    "timestamp": 1_793_095_304,
                    "event": "upstream_key_rate_limited",
                    "status": 429,
                },
                {
                    "timestamp": 1_793_095_305,
                    "event": "upstream_key_quota_exceeded",
                    "status": 429,
                },
                {
                    "timestamp": 1_793_095_306,
                    "event": "upstream_key_auth_failure",
                    "status": 401,
                },
            ],
        )
        capture = first.parent / "diagnostics/model_io_capture.jsonl"
        self.write_jsonl(
            capture,
            [
                {
                    "captured_at": "2026-10-27T10:00:30+00:00",
                    "event": "model_io_capture",
                    "stage": "dedup.batch",
                }
            ],
        )

        report = aggregate_audit_observability(
            self.result,
            window_hours=24,
            now=self.now,
        )

        self.assertEqual(report["business"]["files"], 2)
        self.assertEqual(report["business"]["business_attempts"], 2)
        self.assertEqual(report["business"]["logical_llm_requests"], 2)
        self.assertEqual(report["business"]["cache_status"]["hit"], 1)
        self.assertEqual(report["business"]["cache_status"]["miss"], 1)
        self.assertEqual(report["business"]["protocol_failures"], 1)
        self.assertEqual(report["business"]["malformed_records"], 1)
        self.assertEqual(report["business"]["diagnostic_capture"]["files"], 1)
        self.assertEqual(report["business"]["diagnostic_capture"]["rows"], 1)

        rolling = report["rolling"]
        self.assertEqual(rolling["proxy_requests"], 4)
        self.assertEqual(rolling["upstream_attempts"], 2)
        self.assertEqual(rolling["rate_limit_429"], 1)
        self.assertEqual(rolling["quota"], 1)
        self.assertEqual(rolling["auth"], 1)
        self.assertEqual(rolling["transient"], 1)
        self.assertEqual(rolling["cache_hit"], 1)
        self.assertEqual(rolling["cache_miss"], 1)
        self.assertEqual(rolling["parse_failures"], 1)

    def test_embedding_gateway_has_separate_rolling_counts(self) -> None:
        self.write_jsonl(
            self.runtime / "embedding_gateway_audit.jsonl",
            [
                {"timestamp": self.now - 10, "event": "proxy_request", "status": 200},
                {"timestamp": self.now - 9, "event": "proxy_request", "status": 429},
                {
                    "timestamp": self.now - 8,
                    "event": "upstream_key_rate_limited",
                    "status": 429,
                },
                {"timestamp": self.now - 7, "event": "proxy_error", "status": 503},
            ],
        )
        report = aggregate_audit_observability(
            self.result,
            window_hours=1,
            now=self.now,
        )
        embedding = report["gateway"]["embedding"]
        self.assertEqual(embedding["requests"], 2)
        self.assertEqual(embedding["upstream_429"], 1)
        self.assertEqual(embedding["rate_limit_429"], 1)
        self.assertEqual(embedding["transient"], 1)
        self.assertEqual(report["rolling"]["bge_requests"], 2)
        self.assertEqual(report["rolling"]["bge_429"], 1)

    def test_missing_audits_are_reported_as_unavailable_not_zero_records(self) -> None:
        report = aggregate_audit_observability(
            self.result,
            window_hours=1,
            now=self.now,
        )
        self.assertFalse(report["business"]["exists"])
        self.assertFalse(report["gateway"]["llm"]["exists"])
        self.assertEqual(report["business"]["business_attempts"], 0)
        self.assertIsNone(report["business"]["last_timestamp"])


if __name__ == "__main__":
    unittest.main()
