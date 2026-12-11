"""Render QA cutoff replay reports (Markdown, HTML, JSON, CSV, JSONL) and CLI entrypoint."""

from __future__ import annotations

import argparse
import csv
import html
import io
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_bytes
from mem_eval.common.hashing import sha256_file
from mem_eval.sut.observer import snapshot_value

CSV_FIELDS: tuple[str, ...] = (
    "run_id",
    "model",
    "thinking_enabled",
    "source_id",
    "query_id",
    "history_id",
    "canonical_family",
    "raw_family",
    "context_profile_id",
    "feature_arm",
    "top_k",
    "status",
    "protocol_id",
    "primary_metric_name",
    "primary_metric_value",
    "judge_score",
    "judge_passed",
    "answer",
    "invalid_answer",
    "event_recall_at_k",
    "event_hit_count",
    "relevant_event_count",
    "session_recall_at_k",
    "session_hit_count",
    "gold_session_count",
    "judge_output_count",
    "cache_status",
    "upstream_requests",
    "prompt_tokens",
    "completion_tokens",
    "latency_ms",
    "answer_latency_ms",
    "judge_latency_ms",
    "source_memory_retrieval_e2e_wall_ms",
    "source_storage_recall_wall_ms",
)

_ROLE_FIELDS = ("role", "model", "thinking", "reasoning_effort", "configuration_source")
_ROLE_HEADERS = ("Role", "Model", "Thinking", "Reasoning effort", "Config source")
_EVENT_HEADERS = (
    "Scope",
    "Top K",
    "Macro",
    "Micro",
    "Graded queries",
    "Hit events",
    "Relevant events",
)
_SESSION_HEADERS = (
    "Scope",
    "Top K",
    "Macro",
    "Micro",
    "Graded queries",
    "Hit sessions",
    "Gold sessions",
)
_OP_HEADERS = (
    "Top K",
    "Queries",
    "Status",
    "Invalid answers",
    "Judge outputs",
    "Upstream requests",
    "Prompt tokens",
    "Completion tokens",
)


def _markdown_cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value).replace("|", "\\|")


def _html_cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return html.escape(str(value))


def _recall_rows(
    recall_by_cutoff: Mapping[str, Mapping[str, Any]],
    cutoffs: Sequence[int],
    count_keys: tuple[str, str],
) -> list[list[Any]]:
    hit_key, total_key = count_keys
    rows: list[list[Any]] = []
    for cutoff in cutoffs:
        recall = recall_by_cutoff[str(cutoff)]
        entries: list[tuple[str, Mapping[str, Any]]] = [("overall", recall["overall"])]
        for source, values in recall["by_source"].items():
            entries.append((f"source:{source}", values))
        for scope, values in entries:
            rows.append(
                [
                    scope,
                    cutoff,
                    values["macro_recall"],
                    values["micro_recall"],
                    values["graded_query_count"],
                    values[hit_key],
                    values[total_key],
                ]
            )
    return rows


def _report_tables(
    report: Mapping[str, Any],
    cutoffs: Sequence[int],
) -> list[tuple[str, Sequence[str], list[list[Any]]]]:
    tables: list[tuple[str, Sequence[str], list[list[Any]]]] = []
    model_roles = report.get("model_roles", ())
    if model_roles:
        role_rows = [[role.get(name) for name in _ROLE_FIELDS] for role in model_roles]
        tables.append(("Model Roles", _ROLE_HEADERS, role_rows))

    score_headers = ["Source", "Family", "Raw family", "Metric", "N"]
    score_headers.extend(f"top{cutoff}" for cutoff in cutoffs)
    score_rows: list[list[Any]] = []
    for score in report["primary_scores"]:
        by_cutoff = score["scores_by_cutoff"]
        row: list[Any] = [
            score["source_id"],
            score["canonical_family"],
            score["raw_family"],
            score["metric_name"],
            score["query_count"],
        ]
        row.extend(by_cutoff.get(str(cutoff)) for cutoff in cutoffs)
        score_rows.append(row)
    tables.append(("Primary Scores", score_headers, score_rows))

    tables.append(
        (
            "Event Recall",
            _EVENT_HEADERS,
            _recall_rows(
                report["event_recall_by_cutoff"],
                cutoffs,
                ("hit_event_count", "relevant_event_count"),
            ),
        )
    )
    tables.append(
        (
            "Session Recall",
            _SESSION_HEADERS,
            _recall_rows(
                report["session_recall_by_cutoff"],
                cutoffs,
                ("hit_session_count", "gold_session_count"),
            ),
        )
    )

    op_rows: list[list[Any]] = []
    for cutoff in cutoffs:
        values = report["operational_by_cutoff"][str(cutoff)]
        op_rows.append(
            [
                cutoff,
                values["query_count"],
                json.dumps(values["status_counts"], sort_keys=True),
                values["invalid_answer_count"],
                values["judge_output_count"],
                values["upstream_requests"],
                values["prompt_tokens"],
                values["completion_tokens"],
            ]
        )
    tables.append(("Operational Summary", _OP_HEADERS, op_rows))
    return tables


def render_markdown(report: Mapping[str, Any], cutoffs: Sequence[int]) -> str:
    """Render a QA replay report dictionary to Markdown."""
    model_info = report["model"]
    lines = [
        "# QA Replay Report",
        "",
        f"- Replay run: `{report['replay_run_id']}`",
        f"- Source run: `{report['source_run_id']}`",
        f"- Model: `{model_info['answer_judge_model']}`",
        f"- Thinking enabled: `{model_info['answer_judge_thinking_enabled']}`",
        f"- Queries: {report['query_count']}",
        f"- Results: {report['result_count']}",
    ]
    for title, headers, rows in _report_tables(report, cutoffs):
        lines.extend(
            [
                "",
                f"## {title}",
                "",
                "| " + " | ".join(headers) + " |",
                "| " + " | ".join("---" for _ in headers) + " |",
            ]
        )
        for row in rows:
            lines.append("| " + " | ".join(_markdown_cell(value) for value in row) + " |")
    lines.extend(
        [
            "",
            "## Artifacts",
            "",
            "- `report.json`: machine-readable report",
            "- `query_results.csv`: one row per query and topK",
            "- `query_details.jsonl`: complete answer raw output, judge outputs, "
            "and protocol artifacts",
            "- `run_meta.json`: run identity, output hashes, and export metadata",
            "",
        ]
    )
    return "\n".join(lines) + "\n"


def _html_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    head = "".join(f"<th>{html.escape(name)}</th>" for name in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{_html_cell(value)}</td>" for value in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def render_html(report: Mapping[str, Any], cutoffs: Sequence[int]) -> str:
    """Render a self-contained HTML summary document for a QA replay report."""
    model_info = report["model"]
    sections = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>QA Replay Report — {html.escape(str(report['replay_run_id']))}</title>",
        "<style>body{font-family:system-ui,sans-serif;margin:24px;color:#1f2937}"
        "table{border-collapse:collapse;margin:12px 0;width:100%}"
        "th,td{border:1px solid #d1d5db;padding:6px 10px;text-align:left}"
        "th{background:#f3f4f6}code{background:#f3f4f6;padding:2px 4px}</style>",
        "</head><body><h1>QA Replay Report</h1><ul>",
        f"<li>Replay run: <code>{_html_cell(report['replay_run_id'])}</code></li>",
        f"<li>Source run: <code>{_html_cell(report['source_run_id'])}</code></li>",
        f"<li>Model: <code>{_html_cell(model_info['answer_judge_model'])}</code></li>",
        f"<li>Thinking enabled: "
        f"<code>{_html_cell(model_info['answer_judge_thinking_enabled'])}</code></li>",
        f"<li>Queries: {_html_cell(report['query_count'])}</li>",
        f"<li>Results: {_html_cell(report['result_count'])}</li></ul>",
    ]
    for title, headers, rows in _report_tables(report, cutoffs):
        sections.append(f"<h2>{html.escape(title)}</h2>")
        sections.append(_html_table(headers, rows))
    sections.append("</body></html>\n")
    return "\n".join(sections)


def render_report_json(payload: Mapping[str, Any]) -> str:
    """Serialize a replay report or metadata mapping into deterministic pretty JSON."""
    rendered = json.dumps(snapshot_value(payload), ensure_ascii=False, indent=2, sort_keys=True)
    return f"{rendered}\n"


def render_csv(
    rows: Sequence[Mapping[str, Any]],
    fieldnames: Sequence[str] = CSV_FIELDS,
) -> str:
    """Serialize derived per-query replay rows into UTF-8 CSV text."""
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(fieldnames), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({field: row.get(field, "") for field in fieldnames})
    return buffer.getvalue()


def render_details_jsonl(
    payloads: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    export_context: Mapping[str, str],
) -> str:
    """Serialize complete per-query replay payloads and export annotations as JSONL."""
    if len(payloads) != len(rows):
        raise ValueError("payload and derived row counts differ")
    lines: list[str] = []
    for payload, row in zip(payloads, rows, strict=True):
        detail = {
            **payload,
            "export": {
                "run_id": export_context["run_id"],
                "model": export_context["model"],
                "thinking_enabled": export_context["thinking_enabled"],
                "event_recall_at_k": row["event_recall_at_k"],
                "session_recall_at_k": row["session_recall_at_k"],
            },
        }
        lines.append(
            json.dumps(
                snapshot_value(detail), ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        )
    return "\n".join(lines) + ("\n" if lines else "")


def _line_count(path: Path) -> int:
    if not path.is_file():
        return 0
    with path.open(encoding="utf-8") as handle:
        return sum(1 for _ in handle)


def _artifact_record(path: Path) -> Mapping[str, Any]:
    return {"path": path.name, "sha256": sha256_file(path), "size_bytes": path.stat().st_size}


def build_run_meta(
    bundle: Any,
    *,
    source_deployment: str | Path | None,
    artifact_records: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Assemble ``run_meta.json`` linking replay identity and artifact hashes."""
    resolved = Path(source_deployment).expanduser().resolve() if source_deployment else None
    return {
        "schema_version": bundle.report["schema_version"],
        "report_kind": bundle.report["report_kind"],
        "created_at": bundle.created_at,
        "replay_result": str(bundle.replay_root),
        "replay_run_id": bundle.replay_root.name,
        "source_run_id": str(bundle.summary.get("source_run_id", "")),
        "source_result": bundle.manifest.get("source_result"),
        "source_migration_manifest_sha256": bundle.manifest.get("source_migration_manifest_sha256"),
        "model": bundle.report["model"],
        "model_roles": bundle.report["model_roles"],
        "source_deployment": (str(resolved) if resolved else None),
        "source_deployment_identity_sha256": (
            sha256_file(resolved / ".release/identity.json") if resolved is not None else None
        ),
        "cutoffs": list(bundle.cutoffs),
        "query_count": bundle.report["query_count"],
        "result_count": bundle.report["result_count"],
        "source_query_counts": bundle.report["source_query_counts"],
        "active_task_error_count": _line_count(bundle.replay_root / "task-errors.jsonl"),
        "archived_task_error_count": _line_count(
            bundle.replay_root / "task-errors.pre_resume.jsonl"
        ),
        "artifacts": dict(artifact_records),
    }


def write_replay_export_artifacts(
    output: Path,
    bundle: Any,
    source_deployment: str | Path | None = None,
) -> dict[str, str]:
    """Atomically write report JSON, Markdown, CSV, JSONL, and ``run_meta.json``."""
    report_path = output / "report.json"
    markdown_path = output / "report.md"
    csv_path = output / "query_results.csv"
    details_path = output / "query_details.jsonl"
    run_meta_path = output / "run_meta.json"

    atomic_write_bytes(report_path, render_report_json(bundle.report).encode("utf-8"))
    atomic_write_bytes(
        markdown_path, render_markdown(bundle.report, bundle.cutoffs).encode("utf-8")
    )
    atomic_write_bytes(csv_path, render_csv(bundle.rows, CSV_FIELDS).encode("utf-8"))
    export_context = {
        "run_id": str(bundle.summary.get("source_run_id", bundle.replay_root.name)),
        "model": str(bundle.manifest.get("answer_judge_model", "")),
        "thinking_enabled": str(bundle.manifest.get("answer_judge_thinking_enabled", "")),
    }
    atomic_write_bytes(
        details_path,
        render_details_jsonl(bundle.payloads, bundle.rows, export_context).encode("utf-8"),
    )
    artifact_records = {
        "report_json": _artifact_record(report_path),
        "report_markdown": _artifact_record(markdown_path),
        "query_results_csv": _artifact_record(csv_path),
        "query_details_jsonl": _artifact_record(details_path),
    }
    run_meta = build_run_meta(
        bundle, source_deployment=source_deployment, artifact_records=artifact_records
    )
    atomic_write_bytes(run_meta_path, render_report_json(run_meta).encode("utf-8"))
    return {
        "report_json": str(report_path),
        "report_markdown": str(markdown_path),
        "query_results_csv": str(csv_path),
        "query_details_jsonl": str(details_path),
        "run_meta_json": str(run_meta_path),
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for exporting QA cutoff replay reports."""
    parser = argparse.ArgumentParser(
        description="Export reporting artifacts from a completed QA cutoff replay."
    )
    parser.add_argument("--replay-result", required=True)
    parser.add_argument(
        "--output",
        help="write derived artifacts here; defaults to the replay result directory",
    )
    parser.add_argument(
        "--source-deployment",
        help="deployment root used to include source model roles in the report",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the QA replay report export CLI."""
    from mem_eval.engine.replay.report_builder import export_qa_replay_report

    args = build_parser().parse_args(argv)
    replay_result = Path(args.replay_result).expanduser().resolve()
    output = Path(args.output).expanduser().resolve() if args.output else None
    source_deployment = (
        Path(args.source_deployment).expanduser().resolve() if args.source_deployment else None
    )
    result = export_qa_replay_report(
        replay_result, output_root=output, source_deployment=source_deployment
    )
    summary = {
        "output_root": result.output_root,
        "row_count": result.row_count,
        "artifacts": dict(result.artifacts),
    }
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 0


__all__ = [
    "CSV_FIELDS",
    "build_parser",
    "build_run_meta",
    "main",
    "render_csv",
    "render_details_jsonl",
    "render_html",
    "render_markdown",
    "render_report_json",
    "write_replay_export_artifacts",
]


if __name__ == "__main__":
    from mem_eval.engine.replay.report_builder import QAReplayReportError

    try:
        raise SystemExit(main())
    except (OSError, QAReplayReportError, ValueError) as exc:
        sys.stderr.write(f"qa replay report export failed: {exc}\n")
        raise SystemExit(1) from exc
