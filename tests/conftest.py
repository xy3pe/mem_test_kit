"""Shared test-session guardrails and isolation helpers for mem_test_kit.

Provides CPython 3.11/3.12 ``ast.parse`` thread-safety serialization (gh-106905,
aligned with agent-memory) without importing external SUT packages so offline
architecture and unit tests run deterministically.
"""

from __future__ import annotations

import ast
import functools
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

_AST_RACE_MESSAGE = "AST constructor recursion depth mismatch"
_AST_PARSE_ATTEMPTS = 4
_AST_PARSE_LOCK = threading.RLock()


def _guard_ast_parse(parse: Callable[..., Any]) -> Callable[..., Any]:
    """Serialize ``ast.parse`` calls to avoid CPython 3.11/3.12 gh-106905 races."""

    @functools.wraps(parse)
    def guarded(source: Any, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(_AST_PARSE_ATTEMPTS):
            try:
                with _AST_PARSE_LOCK:
                    return parse(source, *args, **kwargs)
            except SystemError as exc:
                if _AST_RACE_MESSAGE not in str(exc) or attempt == _AST_PARSE_ATTEMPTS - 1:
                    raise
                time.sleep(0.01 * (attempt + 1))
        raise RuntimeError("unreachable")  # pragma: no cover

    return guarded


@pytest.fixture(scope="session", autouse=True)
def _serialize_source_parsing() -> Iterator[None]:
    """Install thread-safe ``ast.parse`` wrapper for the test session."""
    original = ast.parse
    ast.parse = _guard_ast_parse(original)
    try:
        yield
    finally:
        ast.parse = original
