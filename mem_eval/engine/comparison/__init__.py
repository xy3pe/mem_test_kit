"""Paired comparison helpers for canonical memory evaluation runs."""

from __future__ import annotations

from mem_eval.engine.comparison.canonical_comparison import (
    CACHE_HIT_RATE_DIFF_WARN_THRESHOLD,
    ArmReport,
    ArmSpec,
    CanonicalComparisonError,
    build_canonical_comparison,
    build_parser,
    load_arm_report,
    main,
    parse_arm_spec,
    render_markdown,
)
from mem_eval.engine.comparison.native_comparison import (
    NativeSmokeRequest,
    load_source_selections,
    run_native_smoke,
)

__all__ = [
    "CACHE_HIT_RATE_DIFF_WARN_THRESHOLD",
    "ArmReport",
    "ArmSpec",
    "CanonicalComparisonError",
    "NativeSmokeRequest",
    "build_canonical_comparison",
    "build_parser",
    "load_arm_report",
    "load_source_selections",
    "main",
    "parse_arm_spec",
    "render_markdown",
    "run_native_smoke",
]
