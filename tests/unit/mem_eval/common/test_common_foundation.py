"""Offline unit tests for mem_eval.common foundation utilities."""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from mem_eval.common.atomic_io import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    file_lock,
)
from mem_eval.common.errors import (
    AuthError,
    ConfigError,
    ContractError,
    ExitCode,
    LockConflictError,
    RateLimitError,
    TransientUpstreamError,
    is_retryable,
)
from mem_eval.common.hashing import (
    canonical_sha256,
    resolve_llm_cache_namespace,
    sha256_bytes,
    sha256_file,
)
from mem_eval.common.logging_utils import SecretRedactingFilter, redact_secrets
from mem_eval.common.repo_url import normalize_repo_url, short_repo_label, validate_http_url
from mem_eval.common.timefmt import SHANGHAI_TZ, format_duration, format_shanghai, now_iso


class CommonFoundationTests(unittest.TestCase):
    """Verify deterministic behavior of shared foundation modules."""

    def test_error_hierarchy_and_retry_classification(self) -> None:
        self.assertFalse(is_retryable(ContractError("bad schema")))
        self.assertFalse(is_retryable(ConfigError("bad config")))
        self.assertFalse(is_retryable(LockConflictError("busy")))
        self.assertFalse(is_retryable(AuthError("401")))
        self.assertTrue(is_retryable(RateLimitError("429", status_code=429)))
        self.assertTrue(is_retryable(TransientUpstreamError("503", status_code=503)))
        self.assertTrue(is_retryable(TimeoutError("timeout")))
        self.assertEqual(int(ExitCode.CONFIG_ERROR), 2)
        self.assertEqual(int(ExitCode.TIME_BOXED), 3)
        self.assertEqual(int(ExitCode.LOCK_CONFLICT), 4)

    def test_hashing_and_endpoint_agnostic_cache_namespace(self) -> None:
        self.assertEqual(canonical_sha256({"b": 1, "a": 2}), canonical_sha256({"a": 2, "b": 1}))
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "data.bin"
            payload = b"mem-eval-foundation-bytes"
            sample.write_bytes(payload)
            self.assertEqual(sha256_file(sample), sha256_bytes(payload))

        http_ns = resolve_llm_cache_namespace(
            "http://113.46.219.251/v1/chat/completions",
            "DeepSeek-V4.1-Flash-1017",
            logical_model_id="vendor-primary",
        )
        https_ns = resolve_llm_cache_namespace(
            "https://113.46.219.251/v1/chat/completions",
            "DeepSeek-V4.1-Flash-1017",
            logical_model_id="vendor-primary",
        )
        self.assertEqual(http_ns, https_ns)
        self.assertEqual(http_ns, "vendor-primary|DeepSeek-V4.1-Flash-1017")
        fallback_ns = resolve_llm_cache_namespace(
            "https://example.invalid/v1/chat/completions",
            "model-a",
        )
        self.assertEqual(fallback_ns, "https://example.invalid/v1/chat/completions|model-a")

    def test_atomic_io_and_file_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_json = root / "nested" / "state.json"
            atomic_write_json(target_json, {"ok": True, "n": 3}, mode=0o644)
            self.assertIn('"ok": true', target_json.read_text(encoding="utf-8"))
            self.assertEqual(target_json.stat().st_mode & 0o777, 0o644)

            target_txt = root / "report.md"
            atomic_write_text(target_txt, "# ok\n")
            self.assertEqual(target_txt.read_text(encoding="utf-8"), "# ok\n")

            target_bin = root / "blob.bin"
            atomic_write_bytes(target_bin, b"\x00\x01")
            self.assertEqual(target_bin.read_bytes(), b"\x00\x01")

            lock_file = root / ".lock"
            with file_lock(lock_file):
                self.assertTrue(lock_file.is_file())

    def test_timefmt_and_repo_url(self) -> None:
        self.assertEqual(str(SHANGHAI_TZ), "Asia/Shanghai")
        self.assertTrue(now_iso(utc=True).endswith("+00:00"))
        self.assertEqual(format_shanghai("2026-12-10T00:00:00Z"), "2026-12-10 08:00:00")
        self.assertEqual(format_duration(None), "-")
        self.assertEqual(format_duration(12.34), "12.3s")
        self.assertEqual(format_duration(125), "2m 05s")
        self.assertEqual(format_duration(3665), "1h 01m 05s")

        self.assertEqual(
            short_repo_label("https://gitcode.com/openJiuwen/agent-memory.git"),
            "openJiuwen/agent-memory",
        )
        self.assertEqual(
            short_repo_label("git@github.com:xy3pe/mem_test_kit.git"),
            "xy3pe/mem_test_kit",
        )
        self.assertEqual(
            normalize_repo_url("https://github.com/xy3pe/mem_test_kit/"),
            "https://github.com/xy3pe/mem_test_kit",
        )
        self.assertEqual(
            validate_http_url("https://example.invalid/v1/"),
            "https://example.invalid/v1",
        )
        with self.assertRaises(ValueError):
            validate_http_url("https://user:pass@example.invalid/v1")

    def test_logging_redacts_secrets(self) -> None:
        secret = "sk-" + ("AbCdEf123456" * 2)
        masked = redact_secrets(f"Authorization: Bearer tok1234567890 key={secret}")
        self.assertNotIn(secret, masked)
        self.assertNotIn("tok1234567890", masked)
        self.assertIn("***REDACTED***", masked)

        filt = SecretRedactingFilter()
        rec = logging.LogRecord("test", logging.INFO, __file__, 1, "token=%s", (secret,), None)
        self.assertTrue(filt.filter(rec))
        self.assertNotIn(secret, rec.getMessage())


if __name__ == "__main__":
    unittest.main()
