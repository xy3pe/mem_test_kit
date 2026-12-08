"""Build a paired comparison report from isolated canonical run reports."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CACHE_HIT_RATE_DIFF_WARN_THRESHOLD = 0.05


class CanonicalComparisonError(RuntimeError):
    """Canonical reports cannot be compared without changing evaluation semantics."""


@dataclass(frozen=True)
class ArmReport:
    name: str
    path: Path
    run_root: Path | None
    payload: Mapping[str, Any]

    @property
    def campaign(self) -> Mapping[str, Any]:
        value = self.payload.get("campaign")
        if not isinstance(value, Mapping):
            raise CanonicalComparisonError(f"{self.name}: campaign must be an object")
        return value

    @property
    def groups(self) -> tuple[Mapping[str, Any], ...]:
        value = self.payload.get("groups")
        if not isinstance(value, list) or not all(
            isinstance(item, Mapping) for item in value
        ):
            raise CanonicalComparisonError(f"{self.name}: groups must be an array")
        return tuple(value)

    @property
    def extra(self) -> Mapping[str, Any]:
        value = self.payload.get("extra")
        if not isinstance(value, Mapping):
            raise CanonicalComparisonError(f"{self.name}: extra must be an object")
        return value


@dataclass(frozen=True)
class ArmSpec:
    name: str
    report_path: Path


def _read_json(path: Path) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CanonicalComparisonError(f"cannot read report {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CanonicalComparisonError(f"report must be a JSON object: {path}")
    return payload


def load_arm_report(spec: ArmSpec) -> ArmReport:
    path = spec.report_path.expanduser().resolve()
    if path.is_dir():
        if (path / "experiment/report.json").is_file():
            run_root = path
            path = path / "experiment/report.json"
        elif (path / "report.json").is_file():
            run_root = (
                path.parent
                if path.name == "experiment"
                and (path.parent / "artifacts").is_dir()
                else None
            )
            path = path / "report.json"
        else:
            raise CanonicalComparisonError(f"arm report is missing under: {path}")
    else:
        candidate_root = path.parent.parent
        run_root = (
            candidate_root
            if path.parent.name == "experiment"
            and (candidate_root / "artifacts").is_dir()
            else None
        )
    if not path.is_file():
        raise CanonicalComparisonError(f"arm report is missing: {path}")
    payload = _read_json(path)
    if payload.get("report_kind") != "canonical_memory_evaluation":
        raise CanonicalComparisonError(f"{spec.name}: not an evaluation report")
    if payload.get("schema_version") != 3:
        raise CanonicalComparisonError(f"{spec.name}: unsupported report schema")
    return ArmReport(spec.name, path, run_root, payload)


def parse_arm_spec(value: str) -> ArmSpec:
    name, separator, path = value.partition("=")
    name = name.strip()
    path = path.strip()
    if not separator or not name or not path:
        raise ValueError("--arm must use NAME=REPORT_OR_RUN_DIRECTORY")
    return ArmSpec(name, Path(path))


def _metric_value(group: Mapping[str, Any], path: Sequence[str]) -> float | int | None:
    value: Any = group.get("metrics", {})
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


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


def _group_summary(
    group: Mapping[str, Any],
    audited_cost: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    result = {
        "status_counts": dict(group["metrics"].get("status_counts", {})),
        "retrieval_query_count": int(
            group["metrics"].get("retrieval_query_count", 0)
        ),
        "qa_query_count": int(group["metrics"].get("qa_query_count", 0)),
        "graded_retrieval_count": int(
            group["metrics"].get("graded_retrieval_count", 0)
        ),
        "event_recall": _metric_value(
            group, ("event_metrics", f"recall@{group['top_k']}")
        ),
        "event_precision": _metric_value(
            group, ("event_metrics", f"precision@{group['top_k']}")
        ),
        "event_hit": _metric_value(
            group, ("event_metrics", f"hit@{group['top_k']}")
        ),
        "session_recall": _metric_value(
            group, ("session_metrics", f"session_recall@{group['top_k']}")
        ),
        "primary_metric_name": str(
            group["metrics"].get("primary_score", {}).get("name", "")
        ),
        "primary_metric_value": _metric_value(
            group, ("primary_score", "value")
        ),
        "answer_context_tokens": _metric_value(
            group, ("extra_metrics", "answer_context_tokens", "mean")
        ),
        "returned_text_tokens": _metric_value(
            group, ("extra_metrics", "returned_text_tokens", "mean")
        ),
        "memory_retrieval_e2e_wall_ms": _metric_value(
            group, ("extra_metrics", "memory_retrieval_e2e_wall_ms", "mean")
        ),
        "storage_recall_wall_ms": _metric_value(
            group, ("extra_metrics", "storage_recall_wall_ms", "mean")
        ),
        "answer_latency_ms": _metric_value(
            group, ("extra_metrics", "answer_latency_ms", "mean")
        ),
        "answer_upstream_latency_ms": _metric_value(
            group, ("extra_metrics", "answer_upstream_latency_ms", "mean")
        ),
        "judge_latency_ms": _metric_value(
            group, ("extra_metrics", "judge_latency_ms", "mean")
        ),
        "judge_upstream_latency_ms": _metric_value(
            group, ("extra_metrics", "judge_upstream_latency_ms", "mean")
        ),
        "total_query_latency_ms": _metric_value(
            group, ("latency_ms", "p50")
        ),
        "wall_latency_ms": (
            _metric_value(group, ("wall_latency_ms", "p50"))
            if _metric_value(group, ("wall_latency_ms", "p50")) is not None
            else _metric_value(group, ("latency_ms", "p50"))
        ),
        "upstream_latency_ms": _metric_value(
            group, ("upstream_latency_ms", "p50")
        ),
        "upstream_sample_count": (
            _metric_value(group, ("upstream_sample_count",))
            if _metric_value(group, ("upstream_sample_count",)) is not None
            else _metric_value(group, ("upstream_latency_ms", "count"))
        ),
        "cache_hit_rate": (
            _metric_value(group, ("cache_hit_rate",))
            if _metric_value(group, ("cache_hit_rate",)) is not None
            else _metric_value(group, ("cache", "hit_rate"))
        ),
        "query_prompt_tokens": _metric_value(
            group, ("usage", "prompt_tokens")
        ),
        "query_completion_tokens": _metric_value(
            group, ("usage", "completion_tokens")
        ),
        "query_total_tokens": _metric_value(
            group, ("usage", "total_tokens")
        ),
        "query_upstream_requests": _metric_value(
            group, ("cache", "upstream_requests")
        ),
    }
    if audited_cost is not None:
        total = audited_cost.get("total")
        if isinstance(total, Mapping):
            result.update(
                {
                    "query_prompt_tokens": total.get("prompt_tokens"),
                    "query_completion_tokens": total.get("completion_tokens"),
                    "query_total_tokens": total.get("total_tokens"),
                    "query_upstream_requests": total.get(
                        "upstream_requests"
                    ),
                }
            )
            if isinstance(total.get("cache"), Mapping):
                cache_counts = total["cache"]
                total_calls = sum(
                    int(value)
                    for value in cache_counts.values()
                    if isinstance(value, int) and not isinstance(value, bool)
                )
                if total_calls > 0:
                    result["cache_hit_rate"] = (
                        int(cache_counts.get("hit", 0)) / total_calls
                    )
    return result


def _usage_totals(usage: Mapping[str, Any]) -> dict[str, int]:
    result = defaultdict(int)
    for stage, origins in usage.items():
        if not isinstance(origins, Mapping):
            continue
        prefix = "embedding" if stage == "embedding" else "construction_llm"
        for _origin, counts in origins.items():
            if not isinstance(counts, Mapping):
                continue
            for name in (
                "attempts",
                "retries",
                "missing_usage",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
            ):
                value = counts.get(name, 0)
                if type(value) is int:
                    result[f"{prefix}_{name}"] += value
    return dict(sorted(result.items()))


def _empty_query_cost() -> dict[str, Any]:
    return {
        "attempts": 0,
        "failures": 0,
        "missing_usage": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "upstream_prompt_tokens": 0,
        "upstream_completion_tokens": 0,
        "upstream_total_tokens": 0,
        "upstream_requests": 0,
        "latency_ms_sum": 0.0,
        "upstream_latency_ms_sum": 0.0,
        "upstream_latency_count": 0,
        "cache": {"hit": 0, "miss": 0, "bypass": 0, "unknown": 0},
    }


def _add_query_cost(target: dict[str, Any], row: Mapping[str, Any]) -> None:
    target["attempts"] += 1
    if row.get("status") not in {None, "success", "succeeded"}:
        target["failures"] += 1
    cache_status = str(row.get("cache_status", "unknown"))
    if cache_status not in target["cache"]:
        cache_status = "unknown"
    target["cache"][cache_status] += 1
    if cache_status != "hit":
        target["upstream_requests"] += 1
    elapsed = row.get("elapsed_ms")
    if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
        target["latency_ms_sum"] += float(elapsed)
        if cache_status != "hit":
            target["upstream_latency_ms_sum"] += float(elapsed)
            target["upstream_latency_count"] += 1
    usage = row.get("usage")
    if not isinstance(usage, Mapping):
        target["missing_usage"] += 1
        return
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if type(prompt) is not int or type(completion) is not int:
        target["missing_usage"] += 1
        return
    total = usage.get("total_tokens")
    if type(total) is not int:
        total = prompt + completion
    target["prompt_tokens"] += prompt
    target["completion_tokens"] += completion
    target["total_tokens"] += total
    if cache_status != "hit":
        target["upstream_prompt_tokens"] += prompt
        target["upstream_completion_tokens"] += completion
        target["upstream_total_tokens"] += total


def _audit_query_costs(arm: ArmReport) -> Mapping[str, Any] | None:
    if arm.run_root is None:
        return None
    audit_root = arm.run_root / "experiment/canonical-worker/query_eval"
    query_root = arm.run_root / "artifacts/canonical/queries"
    if not audit_root.is_dir() or not query_root.is_dir():
        return None
    query_groups: dict[str, tuple[str, str, str]] = {}
    for path in query_root.glob("*.json"):
        payload = _read_json(path)
        query = payload.get("query")
        if not isinstance(query, Mapping):
            continue
        query_id = str(query.get("query_id", "")).strip()
        source_id = str(payload.get("source_id", "")).strip()
        family = str(query.get("canonical_family", "")).strip()
        raw_family = str(query.get("raw_family", ""))
        if query_id and source_id and family:
            query_groups[query_id] = (source_id, family, raw_family)

    by_stage: dict[str, dict[str, Any]] = {}
    by_group: dict[tuple[str, str, str], dict[str, Any]] = {}
    mapped_queries: set[str] = set()
    unmatched_records = 0
    malformed_rows = 0
    for path in audit_root.glob("*/api_audit.jsonl"):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    malformed_rows += 1
                    continue
                if (
                    not isinstance(row, Mapping)
                    or row.get("event") != "model_call_attempt"
                ):
                    continue
                query_id = str(row.get("query_id", "")).strip()
                group = query_groups.get(query_id)
                if group is None:
                    unmatched_records += 1
                    continue
                stage = str(row.get("stage", "") or "unknown")
                _add_query_cost(
                    by_stage.setdefault(stage, _empty_query_cost()), row
                )
                group_cost = by_group.setdefault(
                    group,
                    {"total": _empty_query_cost(), "by_stage": {}},
                )
                _add_query_cost(group_cost["total"], row)
                _add_query_cost(
                    group_cost["by_stage"].setdefault(
                        stage, _empty_query_cost()
                    ),
                    row,
                )
                mapped_queries.add(query_id)
    return {
        "observed_query_count": len(mapped_queries),
        "unmapped_query_count": len(set(query_groups) - mapped_queries),
        "unmatched_record_count": unmatched_records,
        "malformed_row_count": malformed_rows,
        "by_stage": dict(sorted(by_stage.items())),
        "by_group": by_group,
    }


def _cost_summary(
    arm: ArmReport,
    audited_query_costs: Mapping[str, Any] | None,
) -> dict[str, Any]:
    add = arm.extra.get("add", {})
    reuse = arm.extra.get("reuse", {})
    query_costs = (
        audited_query_costs
        if audited_query_costs is not None
        else arm.extra.get("query_costs", {})
    )
    add_by_source: dict[str, Any] = {}
    if isinstance(add, Mapping):
        for source_id, values in sorted(add.items()):
            if not isinstance(values, Mapping):
                continue
            usage = values.get("usage", {})
            add_by_source[str(source_id)] = {
                "history_count": values.get("history_count"),
                "turn_count": values.get("turn_count"),
                "history_wall_ms": values.get("history_wall_ms"),
                "turn_wall_ms": values.get("turn_wall_ms"),
                "usage": _usage_totals(usage) if isinstance(usage, Mapping) else {},
            }
    inherited: dict[str, Any] = {}
    if isinstance(reuse, Mapping) and isinstance(reuse.get("by_source"), Mapping):
        inherited = dict(reuse["by_source"])
    return {
        "add_by_source": add_by_source,
        "inherited_reuse": inherited,
        "query_costs": {
            key: value
            for key, value in query_costs.items()
            if key != "by_group"
        }
        if isinstance(query_costs, Mapping)
        else {},
    }


def _latency_comparability(
    before_hit_rate: float | None,
    after_hit_rate: float | None,
) -> dict[str, Any]:
    warnings: list[str] = []
    before = (
        float(before_hit_rate)
        if isinstance(before_hit_rate, (int, float))
        and not isinstance(before_hit_rate, bool)
        else None
    )
    after = (
        float(after_hit_rate)
        if isinstance(after_hit_rate, (int, float))
        and not isinstance(after_hit_rate, bool)
        else None
    )
    if (before is not None and before > 0.0) or (
        after is not None and after > 0.0
    ):
        warnings.append("cache_hit_rate_nonzero")
    delta = (
        after - before
        if before is not None and after is not None
        else None
    )
    if delta is not None and abs(delta) > CACHE_HIT_RATE_DIFF_WARN_THRESHOLD:
        warnings.append("cache_hit_rate_diff_exceeds_5pct")
    comparable = len(warnings) == 0
    return {
        "comparable": comparable,
        "status": "comparable" if comparable else "not_comparable_due_to_cache",
        "warnings": warnings,
        "hit_rate_before": before,
        "hit_rate_after": after,
        "hit_rate_delta": delta,
    }


def _arm_cache_hit_rate(
    arm: ArmReport,
    audited_query_costs: Mapping[str, Any] | None = None,
) -> float | None:
    if isinstance(audited_query_costs, Mapping):
        by_stage = audited_query_costs.get("by_stage")
        if isinstance(by_stage, Mapping):
            audited_hits = 0
            audited_total = 0
            for values in by_stage.values():
                if not isinstance(values, Mapping):
                    continue
                cache = values.get("cache")
                if not isinstance(cache, Mapping):
                    continue
                for key, value in cache.items():
                    if isinstance(value, int) and not isinstance(value, bool):
                        audited_total += value
                        if key == "hit":
                            audited_hits += value
            if audited_total > 0:
                return audited_hits / audited_total

    query_costs = arm.extra.get("query_costs")
    if isinstance(query_costs, Mapping) and isinstance(
        query_costs.get("by_stage"), Mapping
    ):
        stage_hits = 0
        stage_attempts = 0
        has_upstream_field = False
        for values in query_costs["by_stage"].values():
            if not isinstance(values, Mapping):
                continue
            attempts = values.get("attempts")
            upstream = values.get("upstream_requests")
            if (
                isinstance(attempts, int)
                and not isinstance(attempts, bool)
                and isinstance(upstream, int)
                and not isinstance(upstream, bool)
                and attempts >= upstream >= 0
            ):
                has_upstream_field = True
                stage_attempts += attempts
                stage_hits += attempts - upstream
        if has_upstream_field and stage_attempts > 0:
            return stage_hits / stage_attempts

    hits = 0
    total = 0
    for group in arm.groups:
        metrics = group.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        cache = metrics.get("cache")
        if not isinstance(cache, Mapping):
            continue
        counts = cache.get("counts")
        if not isinstance(counts, Mapping):
            continue
        for key, value in counts.items():
            if isinstance(value, int) and not isinstance(value, bool):
                total += value
                if key == "hit":
                    hits += value
    if total > 0:
        return hits / total
    return None


def _delta(current: Mapping[str, Any], previous: Mapping[str, Any]) -> dict[str, Any]:
    names = (
        "event_recall",
        "event_precision",
        "event_hit",
        "session_recall",
        "primary_metric_value",
        "answer_context_tokens",
        "returned_text_tokens",
        "memory_retrieval_e2e_wall_ms",
        "storage_recall_wall_ms",
        "answer_latency_ms",
        "answer_upstream_latency_ms",
        "judge_latency_ms",
        "judge_upstream_latency_ms",
        "total_query_latency_ms",
        "wall_latency_ms",
        "upstream_latency_ms",
        "cache_hit_rate",
        "query_prompt_tokens",
        "query_completion_tokens",
        "query_total_tokens",
        "query_upstream_requests",
    )
    values: dict[str, Any] = {}
    for name in names:
        before = previous.get(name)
        after = current.get(name)
        if (
            isinstance(before, (int, float))
            and not isinstance(before, bool)
            and isinstance(after, (int, float))
            and not isinstance(after, bool)
        ):
            values[name] = float(after) - float(before)
    values["latency_comparability"] = _latency_comparability(
        previous.get("cache_hit_rate"),
        current.get("cache_hit_rate"),
    )
    return values


def build_canonical_comparison(
    specs: Sequence[ArmSpec],
) -> dict[str, Any]:
    if len(specs) < 2:
        raise CanonicalComparisonError("at least two arms are required")
    if len({spec.name for spec in specs}) != len(specs):
        raise CanonicalComparisonError("arm names must be unique")
    arms = [load_arm_report(spec) for spec in specs]
    audited_query_costs = {
        arm.name: _audit_query_costs(arm) for arm in arms
    }
    reference = arms[0].campaign
    for field in (
        "selection_digest",
        "query_manifest_sha256",
        "frozen_manifest_sha256",
    ):
        expected = reference.get(field)
        if not expected:
            raise CanonicalComparisonError(
                f"{arms[0].name}: campaign lacks {field}"
            )
        for arm in arms[1:]:
            if arm.campaign.get(field) != expected:
                raise CanonicalComparisonError(
                    f"{arm.name}: campaign {field} differs from {arms[0].name}"
                )

    indexed: dict[
        tuple[str, str, str, int], dict[str, Mapping[str, Any]]
    ] = defaultdict(dict)
    for arm in arms:
        seen: set[tuple[str, str, str, int]] = set()
        for group in arm.groups:
            key = _group_key(group)
            if key in seen:
                raise CanonicalComparisonError(
                    f"{arm.name}: duplicate group {key}"
                )
            seen.add(key)
            indexed[key][arm.name] = group
    expected_names = {arm.name for arm in arms}
    for key, values in indexed.items():
        if set(values) != expected_names:
            missing = sorted(expected_names - set(values))
            raise CanonicalComparisonError(
                f"group {key} is missing arms: {missing}"
            )

    group_rows: list[dict[str, Any]] = []
    for key in sorted(indexed):
        audited_groups = {
            arm.name: (
                audited_query_costs[arm.name].get("by_group", {}).get(key[:3])
                if isinstance(audited_query_costs[arm.name], Mapping)
                else None
            )
            for arm in arms
        }
        summaries = {
            arm.name: _group_summary(
                indexed[key][arm.name],
                audited_groups[arm.name],
            )
            for arm in arms
        }
        deltas = {}
        for previous, current in zip(arms, arms[1:]):
            deltas[f"{previous.name}->{current.name}"] = _delta(
                summaries[current.name], summaries[previous.name]
            )
        group_rows.append(
            {
                "source_id": key[0],
                "canonical_family": key[1],
                "raw_family": key[2],
                "top_k": key[3],
                "arms": {
                    arm.name: {
                        **summaries[arm.name],
                        "cost": _cost_summary(
                            arm, audited_query_costs[arm.name]
                        ),
                        "run_id": arm.campaign.get("run_id"),
                        "method_fingerprint": arm.campaign.get(
                            "method_fingerprint"
                        ),
                        "deployment_id": arm.campaign.get("deployment_id"),
                    }
                    for arm in arms
                },
                "deltas": deltas,
            }
        )

    arm_hit_rates = {
        arm.name: _arm_cache_hit_rate(arm, audited_query_costs[arm.name])
        for arm in arms
    }
    overall_latency_comparability = {
        f"{previous.name}->{current.name}": _latency_comparability(
            arm_hit_rates[previous.name],
            arm_hit_rates[current.name],
        )
        for previous, current in zip(arms, arms[1:])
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
                "feature_arms": sorted(
                    {str(group.get("feature_arm", "")) for group in arm.groups}
                ),
                "query_count": arm.payload.get("query_count"),
                "query_cutoff_count": arm.payload.get("query_cutoff_count"),
                "status_counts": dict(arm.payload.get("status_counts", {})),
                "cache_hit_rate": arm_hit_rates[arm.name],
                "cost": _cost_summary(
                    arm, audited_query_costs[arm.name]
                ),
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


def render_markdown(payload: Mapping[str, Any]) -> str:
    arms = payload["arms"]
    names = [str(arm["name"]) for arm in arms]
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
    overall_lat_cmp = payload.get("latency_comparability")
    if isinstance(overall_lat_cmp, Mapping):
        warn_lines = [
            f"- `{pair}`: **{info.get('status')}** "
            f"(before={_fmt(info.get('hit_rate_before'))}, "
            f"after={_fmt(info.get('hit_rate_after'))}, "
            f"warnings={','.join(info.get('warnings') or ())})"
            for pair, info in overall_lat_cmp.items()
            if isinstance(info, Mapping) and not info.get("comparable", True)
        ]
        if warn_lines:
            lines.extend(
                [
                    "",
                    "> **Latency comparability warning (`not_comparable_due_to_cache`)**: "
                    "cache hits are present or differ across arms; do not interpret wall latency "
                    "deltas as algorithm speedups without checking `upstream_latency_ms` or running "
                    "with `cache_mode=bypass`.",
                    "",
                    *warn_lines,
                ]
            )
    lines.extend(
        [
            "",
            "## Add cost",
            "",
            "| arm | kind | source | histories | turns | history P50 ms | embedding tokens | "
            "construction LLM tokens |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for arm in arms:
        add_by_source = arm.get("cost", {}).get("add_by_source", {})
        for source_id, values in sorted(add_by_source.items()):
            usage = values.get("usage", {})
            history_wall = values.get("history_wall_ms", {})
            if not isinstance(history_wall, Mapping):
                history_wall = {}
            lines.append(
                f"| {arm['name']} | new | {source_id} | {_fmt(values.get('history_count'))} | "
                f"{_fmt(values.get('turn_count'))} | "
                f"{_fmt(history_wall.get('p50'))} | "
                f"{_fmt(usage.get('embedding_total_tokens'))} | "
                f"{_fmt(usage.get('construction_llm_total_tokens'))} |"
            )
        inherited_by_source = arm.get("cost", {}).get("inherited_reuse", {})
        if isinstance(inherited_by_source, Mapping):
            for source_id, values in sorted(inherited_by_source.items()):
                if not isinstance(values, Mapping):
                    continue
                usage = values.get("inherited_usage", {})
                usage_totals = (
                    _usage_totals(usage) if isinstance(usage, Mapping) else {}
                )
                history_wall = values.get("inherited_history_wall_ms", {})
                if not isinstance(history_wall, Mapping):
                    history_wall = {}
                lines.append(
                    f"| {arm['name']} | inherited | {source_id} | "
                    f"{_fmt(values.get('history_count'))} | — | "
                    f"{_fmt(history_wall.get('p50'))} | "
                    f"{_fmt(usage_totals.get('embedding_total_tokens'))} | "
                    f"{_fmt(usage_totals.get('construction_llm_total_tokens'))} |"
                )
    lines.extend(
        [
            "",
            "## Query stage cost",
            "",
            "| arm | stage | attempts | failures | prompt tokens | completion tokens | "
            "total tokens | upstream tokens |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for arm in arms:
        stages = arm.get("cost", {}).get("query_costs", {}).get("by_stage", {})
        if not isinstance(stages, Mapping):
            continue
        for stage, values in sorted(stages.items()):
            if not isinstance(values, Mapping):
                continue
            lines.append(
                f"| {arm['name']} | {stage} | {_fmt(values.get('attempts'))} | "
                f"{_fmt(values.get('failures'))} | "
                f"{_fmt(values.get('prompt_tokens'))} | "
                f"{_fmt(values.get('completion_tokens'))} | "
                f"{_fmt(values.get('total_tokens'))} | "
                f"{_fmt(values.get('upstream_total_tokens'))} |"
            )
    lines.extend(
        [
            "",
            "## Effect by source and task family",
            "",
            "| source | family | raw family | N | arm | recall | precision | hit | primary | "
            "context tokens | search ms | storage ms | wall ms | upstream ms (n) | cache hit | query tokens |",
            "| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | "
            "---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for group in payload["groups"]:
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
                f"{group.get('raw_family', '')} | "
                f"{group['top_k']} | {name} | {_fmt(values['event_recall'])} | "
                f"{_fmt(values['event_precision'])} | {_fmt(values['event_hit'])} | "
                f"{_fmt(values['primary_metric_value'])} | "
                f"{_fmt(values['answer_context_tokens'])} | "
                f"{_fmt(values['memory_retrieval_e2e_wall_ms'])} | "
                f"{_fmt(values['storage_recall_wall_ms'])} | "
                f"{_fmt(values.get('wall_latency_ms'))} | "
                f"{upstream_txt} | "
                f"{_fmt(values.get('cache_hit_rate'))} | "
                f"{_fmt(values['query_total_tokens'])} |"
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
    for group in payload["groups"]:
        for delta_name, delta in group["deltas"].items():
            lat_cmp = delta.get("latency_comparability")
            lat_status = (
                str(lat_cmp.get("status", "comparable"))
                if isinstance(lat_cmp, Mapping)
                else "comparable"
            )
            lines.append(
                f"| {group['source_id']} | {group['canonical_family']} | "
                f"{group.get('raw_family', '')} | "
                f"{group['top_k']} | {delta_name} | "
                f"{_fmt(delta.get('event_recall'))} | "
                f"{_fmt(delta.get('event_precision'))} | "
                f"{_fmt(delta.get('event_hit'))} | "
                f"{_fmt(delta.get('primary_metric_value'))} | "
                f"{_fmt(delta.get('answer_context_tokens'))} | "
                f"{_fmt(delta.get('memory_retrieval_e2e_wall_ms'))} | "
                f"{_fmt(delta.get('wall_latency_ms'))} | "
                f"{_fmt(delta.get('upstream_latency_ms'))} | "
                f"{lat_status} | "
                f"{_fmt(delta.get('query_total_tokens'))} |"
            )
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "ArmSpec",
    "CanonicalComparisonError",
    "build_canonical_comparison",
    "load_arm_report",
    "parse_arm_spec",
    "render_markdown",
]
