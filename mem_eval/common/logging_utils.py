"""Structured logging configuration with automatic credential redaction."""

from __future__ import annotations

import logging
import re

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;\"']+"), r"\1***REDACTED***"),
    (re.compile(r"(?i)(private-token\s*[:=]\s*)[^\s,;\"']+"), r"\1***REDACTED***"),
    (re.compile(r"\b(?:sk|ghp|glpat)-[A-Za-z0-9_-]{12,}\b"), "***REDACTED***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "***REDACTED***"),
)


def redact_secrets(text: str) -> str:
    """Mask known API keys, tokens, and Authorization headers in ``text``."""
    masked = text
    for pattern, replacement in _SECRET_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts secrets from formatted log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(arg) if isinstance(arg, str) else arg for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    key: redact_secrets(val) if isinstance(val, str) else val
                    for key, val in record.args.items()
                }
        return True


def configure_logging(
    *,
    level: int = logging.INFO,
    logger_name: str | None = None,
) -> logging.Logger:
    """Configure a logger with structured formatting and secret redaction."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        handler.addFilter(SecretRedactingFilter())
        logger.addHandler(handler)
    return logger
