"""Unit tests for WorkbenchConfig, middleware path/ETag/CSP guards, and error envelopes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mem_eval_workbench.server.config import (
    DEFAULT_LLM_ENDPOINT,
    WorkbenchConfig,
    parse_public_origin,
)
from mem_eval_workbench.server.errors import (
    ConflictError,
    InvalidPathError,
    NotFoundError,
    error_response,
)
from mem_eval_workbench.server.middleware import (
    EXPLORER_CSP,
    REPORT_CSP,
    WORKBENCH_CSP,
    bytes_etag,
    etag_matches,
    file_etag,
    resolve_request_id,
    safe_resolve_subpath,
    safe_resolve_under,
    select_csp,
)


def test_parse_public_origin_and_config_hosts(tmp_path: Path) -> None:
    assert parse_public_origin(None) is None
    assert parse_public_origin("https://bench.example.invalid/") == (
        "https://bench.example.invalid",
        "bench.example.invalid",
    )
    for bad in ("ftp://x", "https://user:pass@x", "https://x/path", "not-a-url"):
        with pytest.raises(ValueError):
            parse_public_origin(bad)

    cfg = WorkbenchConfig(
        bench=tmp_path / "bench",
        sut=tmp_path / "sut",
        root=tmp_path / "tasks",
        public_origin="https://bench.example.invalid",
        port=9001,
    )
    hosts, origins = cfg.allowed_hosts_and_origins()
    assert "bench.example.invalid" in hosts
    assert "127.0.0.1:9001" in hosts
    assert "https://bench.example.invalid" in origins
    assert "http://localhost:9001" in origins
    assert DEFAULT_LLM_ENDPOINT == "https://llm.example.invalid/v1"


def test_path_traversal_guards_reject_escapes(tmp_path: Path) -> None:
    root = tmp_path / "safe"
    root.mkdir()
    child = root / "sub" / "ok.txt"
    child.parent.mkdir()
    child.write_text("hello", encoding="utf-8")

    assert safe_resolve_under(root, "sub", "ok.txt") == child.resolve()
    assert safe_resolve_subpath(root, "sub/ok.txt") == child.resolve()

    for bad_part in ("", ".", "..", "a/b", "a\\b", "x\x00y"):
        with pytest.raises(InvalidPathError):
            safe_resolve_under(root, bad_part)

    for bad_rel in ("", "/etc/passwd", "../secret", "sub/../../escape", "a\x00b"):
        with pytest.raises(InvalidPathError):
            safe_resolve_subpath(root, bad_rel)

    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "escape-link"
    link.symlink_to(outside)
    with pytest.raises(InvalidPathError):
        safe_resolve_under(root, "escape-link")


def test_request_id_etag_csp_and_error_envelope(tmp_path: Path) -> None:
    assert resolve_request_id("req-123_abc") == "req-123_abc"
    generated = resolve_request_id("invalid space header!")
    assert len(generated) == 16

    sample = tmp_path / "f.txt"
    sample.write_bytes(b"payload")
    tag = file_etag(sample.stat(), "v1")
    assert etag_matches(tag, tag) is True
    assert etag_matches(f"W/{tag}", tag) is True
    assert etag_matches("*", tag) is True
    assert etag_matches('"other"', tag) is False
    assert bytes_etag(b"abc") == bytes_etag(b"abc")

    assert select_csp("/") == WORKBENCH_CSP
    assert select_csp("/explorer") == EXPLORER_CSP
    assert select_csp("/explorer/index.html") == EXPLORER_CSP
    assert select_csp("/reports/abc/daily_eval_report.html") == REPORT_CSP
    assert select_csp("/daily-reports/2026-04-12/daily-summary.html") == REPORT_CSP

    resp = error_response(409, "conflict", "locked", "req-9")
    assert resp.status_code == 409
    assert resp.headers["X-Request-ID"] == "req-9"
    body = json.loads(resp.body)
    assert body == {"error": {"code": "conflict", "message": "locked", "request_id": "req-9"}}
    assert ConflictError("x").status_code == 409
    assert NotFoundError("y").status_code == 404
