"""Unit tests for the sealed competitor comparison report helpers and HTML renderer."""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

import pytest

from mem_eval_workbench.reporting.competitor_report import (
    CompetitorComparisonPaths,
    redact_ssn,
    render_competitor_report_html,
    summarize_quality,
    write_competitor_comparison,
)
from mem_eval_workbench.reporting.competitor_report_html import DATASETS, K_VALUES, PHASES, SYSTEMS


def test_redact_ssn_masks_ssn_patterns_only() -> None:
    assert redact_ssn("User SSN is 123-45-6789 today") == "User SSN is •••-••-•••• today"
    assert redact_ssn("Order 12-345-6789 untouched") == "Order 12-345-6789 untouched"


def test_summarize_quality_valid_and_invalid_rows() -> None:
    summary = summarize_quality(
        [
            {"status": "succeeded", "passed": True, "score": 1.0, "metric": "judge_pass"},
            {"status": "succeeded", "passed": False, "score": 0.0, "metric": "judge_pass"},
            {"status": "succeeded", "passed": None, "score": 0.5, "metric": "beam_rubric_mean"},
            {"status": "failed", "passed": None, "score": None, "metric": "judge_pass"},
        ]
    )
    assert summary["succeeded"] == 3
    assert summary["planned"] == 4
    assert summary["binary_count"] == 2
    assert summary["binary_correct"] == 1
    assert summary["beam_mean"] == pytest.approx(0.5)
    assert summary["beam_count"] == 1

    with pytest.raises(ValueError, match="partitioned cleanly"):
        summarize_quality(
            [{"status": "succeeded", "passed": None, "score": 0.5, "metric": "other"}]
        )


def _sample_competitor_payload() -> dict[str, Any]:
    zero_llm = {
        "upstream": 1,
        "hits": 0,
        "misses": 1,
        "bypass": 0,
        "lookups": 1,
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
        "saved_total_tokens": 0,
    }
    zero_emb = {
        "upstream": 1,
        "hits": 1,
        "misses": 1,
        "lookups": 2,
        "prompt_tokens": 30,
        "total_tokens": 30,
        "items": 2,
        "saved_items": 1,
    }
    quality_ok = {
        "succeeded": 2,
        "planned": 2,
        "binary_correct": 2,
        "binary_count": 2,
        "beam_mean": None,
        "beam_count": 0,
    }
    first_ds = next(iter(DATASETS))
    systems: dict[str, Any] = {}
    for system in SYSTEMS:
        systems[system] = {
            "identity": {"commit": f"{system}-sha1234", "model": "deepseek-v3.2"},
            "llm": dict(zero_llm),
            "by_dataset_phase": {ds: {ph: dict(zero_llm) for ph in PHASES} for ds in DATASETS},
            "embedding": {ds: dict(zero_emb) for ds in DATASETS},
            "prompt_lengths": {ds: {"count": 1, "p50": 100, "p95": 100} for ds in DATASETS},
            "quality": dict(quality_ok),
            "audit": {"successful_calls": 2, "failed_calls": 0},
            "quality_by_k": {k: dict(quality_ok) for k in K_VALUES},
            "quality_by_dataset": {ds: dict(quality_ok) for ds in DATASETS},
            "completed_histories": [],
            "returned_evidence": {},
        }
    return {
        "schema_version": 1,
        "generated_at": "2026-12-01T08:00:00+08:00",
        "selection_digest": "sel-123456",
        "history_events": {"h1": 2},
        "llm_configuration": {
            "endpoint": "https://example.invalid/v1",
            "model": "deepseek-v3.2",
            "max_tokens": 4096,
            "thinking": False,
        },
        "temperature": 0,
        "systems": systems,
        "questions": [
            {
                "source": first_ds,
                "query": "q1",
                "title": "Sample Q1",
                "history": "h1",
                "family": "single_fact_recall",
                "question": redact_ssn("SSN 123-45-6789 <script>alert(1)</script>?"),
                "reference": ["mango"],
                "rubric": [],
                "results": {
                    system: {
                        k: {
                            "status": "succeeded",
                            "passed": True,
                            "score": 1.0,
                            "metric": "judge_pass",
                            "answer": "mango",
                            "rationale": "exact",
                            "actual_k": k,
                        }
                        for k in K_VALUES
                    }
                    for system in SYSTEMS
                },
            }
        ],
    }


def test_render_and_write_competitor_comparison_html_escapes_xss(tmp_path: Path) -> None:
    paths_obj = CompetitorComparisonPaths(
        frozen_dir=tmp_path / "frozen",
        agent_dir=tmp_path / "agent",
        competitors_dir=tmp_path / "competitors",
    )
    assert paths_obj.frozen_dir.name == "frozen"

    payload = _sample_competitor_payload()
    html = render_competitor_report_html(payload)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "•••-••-••••" in html
    assert "123-45-6789" not in html
    assert "https://cdn" not in html
    assert "<style>" in html

    out_dir = tmp_path / "out"
    out_dir.mkdir(mode=0o700)
    written = write_competitor_comparison(payload, out_dir)
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o755
    for key in ("json_path", "html_path"):
        out_file = Path(written[key])
        assert out_file.is_file()
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o644
