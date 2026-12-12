"""Deterministic multi-dataset evaluation report builder, renderer, and writer."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_bytes
from mem_eval.common.contracts.benchmark import SelectedBenchmarkBundle
from mem_eval.common.contracts.serialization import ContractError, canonical_sha256
from mem_eval.common.hashing import sha256_bytes
from mem_eval.metrics.report_models import (
    CANONICAL_CUTOFFS,
    REPORT_SCHEMA_VERSION,
    QueryEvaluation,
)
from mem_eval.metrics.report_scoring import group_metrics, summarize_primary_scores


def _selection_payload(bundle: SelectedBenchmarkBundle) -> Mapping[str, Any]:
    diagnostics = bundle.diagnostics
    return {
        "source_id": bundle.source_id,
        "source_version": bundle.source_version,
        "mapping_version": bundle.mapping_version,
        "context_profile": {
            "profile_id": bundle.context_profile.profile_id,
            "source_variant": bundle.context_profile.source_variant,
            "token_budget": bundle.context_profile.token_budget,
        },
        "sampling_algorithm_version": bundle.sampling_algorithm_version,
        "diagnostics": {
            "requested_query_count_by_family": dict(diagnostics.requested_query_count_by_family),
            "eligible_query_count_by_family": dict(diagnostics.eligible_query_count_by_family),
            "actual_query_count_by_family": dict(diagnostics.actual_query_count_by_family),
            "candidate_history_count_by_family": dict(
                diagnostics.candidate_history_count_by_family
            ),
            "selected_history_count_by_family": dict(diagnostics.selected_history_count_by_family),
            "selected_history_count": diagnostics.selected_history_count,
            "history_reuse_count": diagnostics.history_reuse_count,
            "random_tie_break_digest": diagnostics.random_tie_break_digest,
            "capacity_failures": list(diagnostics.capacity_failures),
        },
    }


def _build_selection_payloads(
    selections: Sequence[SelectedBenchmarkBundle],
) -> dict[str, Any]:
    payloads: dict[str, Any] = {}
    for bundle in selections:
        if not isinstance(bundle, SelectedBenchmarkBundle):
            raise ContractError("selections must contain SelectedBenchmarkBundle")
        if bundle.source_id in payloads:
            raise ContractError(f"duplicate selection source: {bundle.source_id}")
        payloads[bundle.source_id] = _selection_payload(bundle)
    return payloads


def build_evaluation_report(
    evaluations: Sequence[QueryEvaluation],
    *,
    selections: Sequence[SelectedBenchmarkBundle] = (),
    campaign: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic canonical evaluation report with content SHA-256."""
    if any(not isinstance(item, QueryEvaluation) for item in evaluations):
        raise ContractError("evaluations must contain QueryEvaluation values")
    query_ids = [(item.query_id, item.top_k) for item in evaluations]
    if len(query_ids) != len(set(query_ids)):
        raise ContractError("evaluation query ids must be unique within each cutoff")
    selection_payloads = _build_selection_payloads(selections)
    if campaign is not None and not isinstance(campaign, Mapping):
        raise ContractError("campaign metadata must be a mapping or None")
    if extra is not None and not isinstance(extra, Mapping):
        raise ContractError("extra report metadata must be a mapping or None")

    grouped: dict[tuple[str, str, str, str, int, str], list[QueryEvaluation]] = defaultdict(list)
    for item in evaluations:
        grouped[
            (
                item.source_id,
                item.canonical_family.value,
                item.protocol_id,
                item.raw_family,
                item.top_k,
                item.feature_arm,
            )
        ].append(item)

    groups = [
        {
            "source_id": key[0],
            "canonical_family": key[1],
            "protocol_id": key[2],
            "raw_family": key[3],
            "top_k": key[4],
            "feature_arm": key[5],
            "metrics": group_metrics(grouped[key]),
        }
        for key in sorted(grouped)
    ]
    status_counts = Counter(item.status for item in evaluations)
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "report_kind": "canonical_memory_evaluation",
        "status_counts": dict(sorted(status_counts.items())),
        "query_count": len({item.query_id for item in evaluations}),
        "query_cutoff_count": len(evaluations),
        "source_ids": sorted({item.source_id for item in evaluations}),
        "selections": selection_payloads,
        "campaign": dict(campaign or {}),
        "extra": dict(extra or {}),
        "groups": groups,
        "source_cutoffs": [
            {
                "source_id": source_id,
                "top_k": top_k,
                "metrics": group_metrics(
                    [
                        item
                        for item in evaluations
                        if item.source_id == source_id and item.top_k == top_k
                    ]
                ),
            }
            for source_id, top_k in sorted({(item.source_id, item.top_k) for item in evaluations})
        ],
    }
    report["report_content_sha256"] = canonical_sha256(report)
    return report


def _markdown_cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value).replace("|", "\\|")


def render_evaluation_markdown(report: Mapping[str, Any]) -> str:
    """Render a canonical evaluation report mapping as Markdown tables."""
    lines = [
        "# Canonical Memory Evaluation Report",
        "",
        f"- Queries: {report.get('query_count', 0)}",
        f"- Sources: {', '.join(report.get('source_ids', [])) or '-'}",
        "",
        (
            "| Source | Family | Protocol | Raw family | Top K | Arm | "
            "Retrieval N | QA N | Primary metric | Score | Recall@N | "
            "Precision@N | Hit@N | Cache hit |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for group in report.get("groups", []):
        metrics = group["metrics"]
        ev_metrics = metrics["event_metrics"]
        primary = metrics["primary_score"]
        cache = metrics["cache"]
        row_values = (
            group["source_id"],
            group["canonical_family"],
            group["protocol_id"],
            group["raw_family"],
            group["top_k"],
            group["feature_arm"],
            metrics["retrieval_query_count"],
            metrics["qa_query_count"],
            primary["name"],
            primary["value"],
            ev_metrics[f"recall@{group['top_k']}"],
            ev_metrics[f"precision@{group['top_k']}"],
            ev_metrics[f"hit@{group['top_k']}"],
            cache["hit_rate"],
        )
        lines.append("| " + " | ".join(_markdown_cell(val) for val in row_values) + " |")
    lines.extend(
        (
            "",
            (
                "| Source | Top K | Graded QA | Accuracy | Graded recall | "
                "Event recall | Session recall |"
            ),
            "| --- | --- | --- | --- | --- | --- | --- |",
        )
    )
    for row in report.get("source_cutoffs", []):
        metrics = row["metrics"]
        cutoff = row["top_k"]
        summary_values = (
            row["source_id"],
            cutoff,
            metrics["judge"]["count"],
            metrics["judge"]["pass_rate"],
            metrics["event_metrics"]["graded_events"],
            metrics["event_metrics"].get(f"recall@{cutoff}"),
            metrics["session_metrics"].get(f"session_recall@{cutoff}"),
        )
        lines.append("| " + " | ".join(_markdown_cell(val) for val in summary_values) + " |")
    return "\n".join(lines) + "\n"


def write_evaluation_report(
    report: Mapping[str, Any],
    output_dir: str | Path,
) -> Mapping[str, Any]:
    """Atomically write report.json and report.md and return their paths and SHA-256 digests."""
    if not isinstance(report, Mapping):
        raise ContractError("report must be a mapping")
    root = Path(output_dir)
    json_bytes = (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    markdown_bytes = render_evaluation_markdown(report).encode("utf-8")
    json_path = root / "report.json"
    markdown_path = root / "report.md"
    atomic_write_bytes(json_path, json_bytes, mode=0o644)
    atomic_write_bytes(markdown_path, markdown_bytes, mode=0o644)
    return {
        "json_path": str(json_path.resolve()),
        "json_sha256": sha256_bytes(json_bytes),
        "markdown_path": str(markdown_path.resolve()),
        "markdown_sha256": sha256_bytes(markdown_bytes),
    }


__all__ = [
    "CANONICAL_CUTOFFS",
    "REPORT_SCHEMA_VERSION",
    "QueryEvaluation",
    "build_evaluation_report",
    "render_evaluation_markdown",
    "summarize_primary_scores",
    "write_evaluation_report",
]
