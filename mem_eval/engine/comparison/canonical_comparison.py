"""Build and render a paired comparison report from isolated canonical run reports."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, atomic_write_text
from mem_eval.engine.comparison.comparison_metrics import (
    CACHE_HIT_RATE_DIFF_WARN_THRESHOLD,
    ArmReport,
    CanonicalComparisonError,
    arm_cache_hit_rate,
    audit_query_costs,
    compute_delta,
    cost_summary,
    group_summary,
    latency_comparability,
    read_json_object,
    usage_totals,
)

_COMPATIBILITY_FIELDS = (
    "selection_digest",
    "query_manifest_sha256",
    "frozen_manifest_sha256",
)


@dataclass(frozen=True)
class ArmSpec:
    """User-supplied comparison arm name and report/run path."""

    name: str
    report_path: Path


def load_arm_report(spec: ArmSpec) -> ArmReport:
    """Resolve, read, and validate a schema-v3 canonical evaluation report for one arm."""
    path = spec.report_path.expanduser().resolve()
    if path.is_dir():
        if (path / "experiment/report.json").is_file():
            run_root: Path | None = path
            path = path / "experiment/report.json"
        elif (path / "report.json").is_file():
            run_root = (
                path.parent
                if path.name == "experiment" and (path.parent / "artifacts").is_dir()
                else None
            )
            path = path / "report.json"
        else:
            raise CanonicalComparisonError(f"arm report is missing under: {path}")
    else:
        candidate_root = path.parent.parent
        run_root = (
            candidate_root
            if path.parent.name == "experiment" and (candidate_root / "artifacts").is_dir()
            else None
        )
    if not path.is_file():
        raise CanonicalComparisonError(f"arm report is missing: {path}")
    payload = read_json_object(path)
    if payload.get("report_kind") != "canonical_memory_evaluation":
        raise CanonicalComparisonError(f"{spec.name}: not an evaluation report")
    if payload.get("schema_version") != 3:
        raise CanonicalComparisonError(f"{spec.name}: unsupported report schema")
    return ArmReport(spec.name, path, run_root, payload)


def parse_arm_spec(value: str) -> ArmSpec:
    """Parse ``NAME=REPORT_OR_RUN_DIRECTORY`` CLI argument into ``ArmSpec``."""
    name, separator, path = value.partition("=")
    name = name.strip()
    path = path.strip()
    if not separator or not name or not path:
        raise ValueError("--arm must use NAME=REPORT_OR_RUN_DIRECTORY")
    return ArmSpec(name, Path(path))


def _validate_campaign_compatibility(arms: Sequence[ArmReport]) -> Mapping[str, Any]:
    reference = arms[0].campaign
    for field in _COMPATIBILITY_FIELDS:
        expected = reference.get(field)
        if not expected:
            raise CanonicalComparisonError(f"{arms[0].name}: campaign lacks {field}")
        for arm in arms[1:]:
            if arm.campaign.get(field) != expected:
                raise CanonicalComparisonError(
                    f"{arm.name}: campaign {field} differs from {arms[0].name}"
                )
    return reference


def _group_key(group: Mapping[str, Any]) -> tuple[str, str, str, int]:
    try:
        return (
            str(group["source_id"]),
            str(group["canonical_family"]),
            str(group.get("raw_family", "")),
            int(group["top_k"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CanonicalComparisonError(
            "canonical comparison group lacks source/family/top_k"
        ) from exc


def _index_arm_groups(
    arms: Sequence[ArmReport],
) -> dict[tuple[str, str, str, int], dict[str, Mapping[str, Any]]]:
    indexed: dict[tuple[str, str, str, int], dict[str, Mapping[str, Any]]] = defaultdict(dict)
    for arm in arms:
        seen: set[tuple[str, str, str, int]] = set()
        for group in arm.groups:
            key = _group_key(group)
            if key in seen:
                raise CanonicalComparisonError(f"{arm.name}: duplicate group {key}")
            seen.add(key)
            indexed[key][arm.name] = group
    expected_names = {arm.name for arm in arms}
    for key, values in indexed.items():
        if set(values) != expected_names:
            missing = sorted(expected_names - set(values))
            raise CanonicalComparisonError(f"group {key} is missing arms: {missing}")
    return indexed


def _build_group_rows(
    arms: Sequence[ArmReport],
    indexed: Mapping[tuple[str, str, str, int], Mapping[str, Mapping[str, Any]]],
    audited_query_costs: Mapping[str, Mapping[str, Any] | None],
) -> list[dict[str, Any]]:
    group_rows: list[dict[str, Any]] = []
    for key in sorted(indexed):
        audited_groups = {
            arm.name: (
                (audited_query_costs[arm.name] or {}).get("by_group", {}).get(key[:3])
                if isinstance(audited_query_costs[arm.name], Mapping)
                else None
            )
            for arm in arms
        }
        summaries = {
            arm.name: group_summary(indexed[key][arm.name], audited_groups[arm.name])
            for arm in arms
        }
        deltas = {
            f"{previous.name}->{current.name}": compute_delta(
                summaries[current.name], summaries[previous.name]
            )
            for previous, current in zip(arms, arms[1:], strict=False)
        }
        group_rows.append(
            {
                "source_id": key[0],
                "canonical_family": key[1],
                "raw_family": key[2],
                "top_k": key[3],
                "arms": {
                    arm.name: {
                        **summaries[arm.name],
                        "cost": cost_summary(arm, audited_query_costs[arm.name]),
                        "run_id": arm.campaign.get("run_id"),
                        "method_fingerprint": arm.campaign.get("method_fingerprint"),
                        "deployment_id": arm.campaign.get("deployment_id"),
                    }
                    for arm in arms
                },
                "deltas": deltas,
            }
        )
    return group_rows


def build_canonical_comparison(specs: Sequence[ArmSpec]) -> dict[str, Any]:
    """Validate campaign alignment across arms and compute paired metrics, costs, and deltas."""
    if len(specs) < 2:
        raise CanonicalComparisonError("at least two arms are required")
    if len({spec.name for spec in specs}) != len(specs):
        raise CanonicalComparisonError("arm names must be unique")
    arms = [load_arm_report(spec) for spec in specs]
    audited_query_costs = {arm.name: audit_query_costs(arm) for arm in arms}
    reference = _validate_campaign_compatibility(arms)
    indexed = _index_arm_groups(arms)
    group_rows = _build_group_rows(arms, indexed, audited_query_costs)

    arm_hit_rates = {
        arm.name: arm_cache_hit_rate(arm, audited_query_costs[arm.name]) for arm in arms
    }
    overall_latency_comparability = {
        f"{previous.name}->{current.name}": latency_comparability(
            arm_hit_rates[previous.name],
            arm_hit_rates[current.name],
        )
        for previous, current in zip(arms, arms[1:], strict=False)
    }

    return {
        "schema_version": 1,
        "report_kind": "canonical_comparison",
        "arms": [
            {
                "name": arm.name,
                "report_path": str(arm.path),
                "run_id": arm.campaign.get("run_id"),
                "method_fingerprint": arm.campaign.get("method_fingerprint"),
                "deployment_id": arm.campaign.get("deployment_id"),
                "feature_arms": sorted({str(group.get("feature_arm", "")) for group in arm.groups}),
                "query_count": arm.payload.get("query_count"),
                "query_cutoff_count": arm.payload.get("query_cutoff_count"),
                "status_counts": dict(arm.payload.get("status_counts", {})),
                "cache_hit_rate": arm_hit_rates[arm.name],
                "cost": cost_summary(arm, audited_query_costs[arm.name]),
            }
            for arm in arms
        ],
        "compatibility": {
            "selection_digest": reference.get("selection_digest"),
            "query_manifest_sha256": reference.get("query_manifest_sha256"),
            "frozen_manifest_sha256": reference.get("frozen_manifest_sha256"),
        },
        "latency_comparability": overall_latency_comparability,
        "groups": group_rows,
    }


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _render_arms_section(arms: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        "# Canonical arm comparison",
        "",
        "| arm | run id | method fingerprint | queries | statuses |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for arm in arms:
        lines.append(
            f"| {arm['name']} | `{arm.get('run_id')}` | "
            f"`{arm.get('method_fingerprint')}` | {_fmt(arm.get('query_count'))} | "
            f"`{json.dumps(arm.get('status_counts', {}), sort_keys=True)}` |"
        )
    return lines


def _render_latency_warnings(payload: Mapping[str, Any]) -> list[str]:
    overall_lat_cmp = payload.get("latency_comparability")
    if not isinstance(overall_lat_cmp, Mapping):
        return []
    warn_lines = [
        f"- `{pair}`: **{info.get('status')}** "
        f"(before={_fmt(info.get('hit_rate_before'))}, "
        f"after={_fmt(info.get('hit_rate_after'))}, "
        f"warnings={','.join(info.get('warnings') or ())})"
        for pair, info in overall_lat_cmp.items()
        if isinstance(info, Mapping) and not info.get("comparable", True)
    ]
    if not warn_lines:
        return []
    return [
        "",
        "> **Latency comparability warning (`not_comparable_due_to_cache`)**: "
        "cache hits are present or differ across arms; do not interpret wall latency "
        "deltas as algorithm speedups without checking `upstream_latency_ms` or running "
        "with `cache_mode=bypass`.",
        "",
        *warn_lines,
    ]


def _render_add_cost_section(arms: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        "",
        "## Add cost",
        "",
        "| arm | kind | source | histories | turns | history P50 ms | embedding tokens | "
        "construction LLM tokens |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm in arms:
        add_by_source = arm.get("cost", {}).get("add_by_source", {})
        for source_id, values in sorted(add_by_source.items()):
            usage = values.get("usage", {})
            history_wall = values.get("history_wall_ms", {})
            if not isinstance(history_wall, Mapping):
                history_wall = {}
            lines.append(
                f"| {arm['name']} | new | {source_id} | {_fmt(values.get('history_count'))} | "
                f"{_fmt(values.get('turn_count'))} | {_fmt(history_wall.get('p50'))} | "
                f"{_fmt(usage.get('embedding_total_tokens'))} | "
                f"{_fmt(usage.get('construction_llm_total_tokens'))} |"
            )
        _append_inherited_rows(lines, arm)
    return lines


def _append_inherited_rows(lines: list[str], arm: Mapping[str, Any]) -> None:
    inherited_by_source = arm.get("cost", {}).get("inherited_reuse", {})
    if not isinstance(inherited_by_source, Mapping):
        return
    for source_id, values in sorted(inherited_by_source.items()):
        if not isinstance(values, Mapping):
            continue
        usage = values.get("inherited_usage", {})
        totals = usage_totals(usage) if isinstance(usage, Mapping) else {}
        history_wall = values.get("inherited_history_wall_ms", {})
        if not isinstance(history_wall, Mapping):
            history_wall = {}
        lines.append(
            f"| {arm['name']} | inherited | {source_id} | "
            f"{_fmt(values.get('history_count'))} | — | "
            f"{_fmt(history_wall.get('p50'))} | "
            f"{_fmt(totals.get('embedding_total_tokens'))} | "
            f"{_fmt(totals.get('construction_llm_total_tokens'))} |"
        )


def _render_query_stage_cost_section(arms: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        "",
        "## Query stage cost",
        "",
        "| arm | stage | attempts | failures | prompt tokens | completion tokens | "
        "total tokens | upstream tokens |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm in arms:
        stages = arm.get("cost", {}).get("query_costs", {}).get("by_stage", {})
        if not isinstance(stages, Mapping):
            continue
        for stage, values in sorted(stages.items()):
            if not isinstance(values, Mapping):
                continue
            lines.append(
                f"| {arm['name']} | {stage} | {_fmt(values.get('attempts'))} | "
                f"{_fmt(values.get('failures'))} | {_fmt(values.get('prompt_tokens'))} | "
                f"{_fmt(values.get('completion_tokens'))} | {_fmt(values.get('total_tokens'))} | "
                f"{_fmt(values.get('upstream_total_tokens'))} |"
            )
    return lines


def _render_effect_tables(
    groups: Sequence[Mapping[str, Any]],
    names: Sequence[str],
) -> list[str]:
    lines = [
        "",
        "## Effect by source and task family",
        "",
        "| source | family | raw family | N | arm | recall | precision | hit | primary | "
        "context tokens | search ms | storage ms | wall ms | upstream ms (n) | cache hit | "
        "query tokens |",
        "| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | "
        "---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for group in groups:
        for name in names:
            values = group["arms"][name]
            upstream_txt = (
                f"{_fmt(values.get('upstream_latency_ms'))} "
                f"({_fmt(values.get('upstream_sample_count'))})"
                if values.get("upstream_latency_ms") is not None
                else f"— ({_fmt(values.get('upstream_sample_count'))})"
            )
            lines.append(
                f"| {group['source_id']} | {group['canonical_family']} | "
                f"{group.get('raw_family', '')} | {group['top_k']} | {name} | "
                f"{_fmt(values['event_recall'])} | {_fmt(values['event_precision'])} | "
                f"{_fmt(values['event_hit'])} | {_fmt(values['primary_metric_value'])} | "
                f"{_fmt(values['answer_context_tokens'])} | "
                f"{_fmt(values['memory_retrieval_e2e_wall_ms'])} | "
                f"{_fmt(values['storage_recall_wall_ms'])} | "
                f"{_fmt(values.get('wall_latency_ms'))} | {upstream_txt} | "
                f"{_fmt(values.get('cache_hit_rate'))} | {_fmt(values['query_total_tokens'])} |"
            )
    lines.extend(
        [
            "",
            "| source | family | raw family | N | delta | recall | precision | hit | primary | "
            "context tokens | search ms | wall ms | upstream ms | latency status | query tokens |",
            "| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | "
            "---: | ---: | ---: | --- | ---: |",
        ]
    )
    for group in groups:
        for delta_name, delta in group["deltas"].items():
            lat_cmp = delta.get("latency_comparability")
            lat_status = (
                str(lat_cmp.get("status", "comparable"))
                if isinstance(lat_cmp, Mapping)
                else "comparable"
            )
            lines.append(
                f"| {group['source_id']} | {group['canonical_family']} | "
                f"{group.get('raw_family', '')} | {group['top_k']} | {delta_name} | "
                f"{_fmt(delta.get('event_recall'))} | {_fmt(delta.get('event_precision'))} | "
                f"{_fmt(delta.get('event_hit'))} | {_fmt(delta.get('primary_metric_value'))} | "
                f"{_fmt(delta.get('answer_context_tokens'))} | "
                f"{_fmt(delta.get('memory_retrieval_e2e_wall_ms'))} | "
                f"{_fmt(delta.get('wall_latency_ms'))} | "
                f"{_fmt(delta.get('upstream_latency_ms'))} | {lat_status} | "
                f"{_fmt(delta.get('query_total_tokens'))} |"
            )
    return lines


def render_markdown(payload: Mapping[str, Any]) -> str:
    """Render a canonical comparison payload into a Markdown report."""
    arms = payload["arms"]
    names = [str(arm["name"]) for arm in arms]
    lines: list[str] = []
    lines.extend(_render_arms_section(arms))
    lines.extend(_render_latency_warnings(payload))
    lines.extend(_render_add_cost_section(arms))
    lines.extend(_render_query_stage_cost_section(arms))
    lines.extend(_render_effect_tables(payload["groups"], names))
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser for comparing completed canonical reports across arms."""
    parser = argparse.ArgumentParser(
        description="Compare completed canonical reports from multiple isolated arms."
    )
    parser.add_argument(
        "--arm",
        action="append",
        required=True,
        help="NAME=REPORT_JSON_OR_RUN_DIRECTORY; repeat in comparison order",
    )
    parser.add_argument("--output-json", type=Path, required=True)
    parser.add_argument("--output-markdown", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint writing canonical comparison JSON and Markdown reports."""
    args = build_parser().parse_args(argv)
    specs = [parse_arm_spec(value) for value in args.arm]
    payload = build_canonical_comparison(specs)
    atomic_write_json(args.output_json, payload, indent=2, sort_keys=True)
    atomic_write_text(args.output_markdown, render_markdown(payload))
    print(
        json.dumps(
            {
                "arms": [arm["name"] for arm in payload["arms"]],
                "groups": len(payload["groups"]),
                "output_json": str(args.output_json.resolve()),
                "output_markdown": str(args.output_markdown.resolve()),
            },
            sort_keys=True,
        )
    )
    return 0


__all__ = [
    "CACHE_HIT_RATE_DIFF_WARN_THRESHOLD",
    "ArmReport",
    "ArmSpec",
    "CanonicalComparisonError",
    "build_canonical_comparison",
    "build_parser",
    "load_arm_report",
    "main",
    "parse_arm_spec",
    "render_markdown",
]

if __name__ == "__main__":
    raise SystemExit(main())
