"""Pure offline aggregation of daily metrics, cache/usage counters, and HTML/JSON reports.

Decoupled from SQLite/RunStore: callers pass a ``job_loader`` callback (returning job
mappings for each attempt directory) or pre-loaded job rows.
"""

from __future__ import annotations

import json
import math
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json, atomic_write_text
from mem_eval.common.logging_utils import redact_secrets
from mem_eval.common.timefmt import format_shanghai, now_iso
from mem_eval.metrics.cache_stats import CacheAggregation, parse_cache_events

JobLoader = Callable[[Path], Sequence[Mapping[str, Any]]]
_CANONICAL_DEPTHS = (10, 20, 50, 100, 200)


def read_json(path: Path) -> Any:
    """Read UTF-8 JSON file at ``path``."""
    return json.loads(path.read_bytes())


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Yield complete newline-terminated JSON objects from ``path``."""
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.endswith("\n") and line.strip():
                yield json.loads(line)


def percentile_distribution(values: Sequence[float]) -> dict[str, float | int | None]:
    """Return n/mean/p50/p70/p90/p99 using linear interpolation."""
    ordered = sorted(values)
    result: dict[str, float | int | None] = {
        "n": len(ordered),
        "mean": (sum(ordered) / len(ordered)) if ordered else None,
    }
    for pct in (50, 70, 90, 99):
        if not ordered:
            result[f"p{pct}"] = None
            continue
        idx = (len(ordered) - 1) * pct / 100.0
        lo = math.floor(idx)
        hi = math.ceil(idx)
        result[f"p{pct}"] = ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)
    return result


def public_error(value: Any) -> str:
    """Redact credentials from an error string and clip to 350 characters."""
    return redact_secrets(str(value))[:350]


def format_local_time(timestamp: str | None) -> str | None:
    """Format an ISO timestamp in Asia/Shanghai as ``MM-DD HH:MM:SS``."""
    if not timestamp:
        return None
    return format_shanghai(timestamp, fmt="%m-%d %H:%M:%S")


def render_html_table(head: Sequence[Any], rows: Sequence[Sequence[Any]]) -> str:
    """Render an escaped HTML table with tabular numeric formatting."""

    def _cell(value: Any) -> str:
        if value is None:
            return "—"
        if isinstance(value, float):
            return f"{value:,.2f}"
        return escape(str(value))

    header_html = "".join(f"<th>{_cell(v)}</th>" for v in head)
    body_html = "".join(
        "<tr>" + "".join(f"<td>{_cell(v)}</td>" for v in row) + "</tr>" for row in rows
    )
    return (
        f"<div class=scroll><table><thead><tr>{header_html}</tr></thead>"
        f"<tbody>{body_html}</tbody></table></div>"
    )


def _collect_canonical_lengths(
    root: Path,
) -> tuple[dict[str, str], dict[str, dict[str, list[int]]]]:
    canon = root / "artifacts/canonical"
    by_history: dict[str, str] = {}
    lengths: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for path in (canon / "histories").glob("*.json"):
        item = read_json(path)
        hist = item["history"]
        src = item["source_id"]
        by_history[hist["history_id"]] = src
        event_lengths = [len(ev["content"]) for ev in hist["events"]]
        lengths[src]["历史事件正文（字符）"].extend(event_lengths)
        lengths[src]["完整历史正文总长（字符）"].append(sum(event_lengths))
    for path in (canon / "queries").glob("*.json"):
        item = read_json(path)
        lengths[item["source_id"]]["问题正文（字符）"].append(len(item["query"]["question"]))
    return by_history, lengths


def _process_job_folder(
    run: Path,
    root: Path,
    job_row: Mapping[str, Any],
    src: str,
    cache_agg: CacheAggregation,
) -> tuple[dict[str, Any], list[list[Any]], Counter[str], dict[str, set[str]]]:
    job_id = str(job_row["job_id"])
    kind = str(job_row["kind"])
    history = str(job_row["history_id"])
    query = job_row.get("query_id")
    status = str(job_row["status"])
    updated = job_row.get("updated_at")
    folder = run / "canonical-worker" / kind / job_id
    events = list(iter_jsonl(folder / "history-events.jsonl"))
    progress = Counter(r["state"] for r in events)
    claim_path = run / "runtime/jobs" / f"{job_id}.json"
    claimed = read_json(claim_path)["job"].get("updated_at") if claim_path.is_file() else None
    ended = updated if status in {"succeeded", "failed", "blocked", "cancelled"} else None
    elapsed = (
        (datetime.fromisoformat(ended) - datetime.fromisoformat(claimed)).total_seconds()
        if claimed and ended
        else None
    )
    saved_cutoffs: dict[str, Any] = {}
    for checkpoint in folder.glob("cutoff-*.json"):
        saved = read_json(checkpoint)["row"]["evaluation"]
        saved_cutoffs[str(saved["top_k"])] = saved["status"]

    job_entry = {
        "source": src,
        "kind": kind,
        "history": history,
        "query": query,
        "status": status,
        "events": dict(progress),
        "last_event": events[-1]["event"] if events else None,
        "directory": os.path.relpath(folder, root),
        "run": run.name,
        "started_at": claimed,
        "ended_at": ended,
        "wall_seconds": elapsed,
        "saved_cutoffs": saved_cutoffs,
    }
    errors: list[list[Any]] = []
    if (folder / "outcome.json").is_file():
        outcome = read_json(folder / "outcome.json")
        if outcome.get("status") in {"failed", "blocked"}:
            errors.append(
                [
                    run.name,
                    src,
                    query or history,
                    outcome.get("failure_class"),
                    public_error(outcome.get("error", "")),
                ]
            )
    wire: Counter[str] = Counter()
    outputs: dict[str, set[str]] = defaultdict(set)
    for audit in iter_jsonl(folder / "api_audit.jsonl"):
        stage = audit.get("stage")
        if (
            audit.get("status") == "success"
            and audit.get("input_sha256")
            and audit.get("output_sha256")
        ):
            outputs[str(audit["input_sha256"])].add(str(audit["output_sha256"]))
            wire["successful_calls"] += 1
            wire["max_tokens_65536"] += int(audit.get("max_tokens") == 65536)
            detail = (audit.get("usage") or {}).get("completion_tokens_details") or {}
            if "reasoning_tokens" in detail:
                wire["calls_with_reasoning_usage"] += 1
                wire["reported_reasoning_tokens"] += int(detail["reasoning_tokens"] or 0)
        if stage and audit.get("event") == "model_call_attempt" and audit.get("status") == "error":
            cache_agg.record_business_error(src, str(stage))
    for row in parse_cache_events(folder / "cache-events.jsonl"):
        cache_agg.record_event(src, kind, row)
    return job_entry, errors, wire, outputs


def _collect_cutoff_scores(
    attempts: Sequence[Path],
    jobs: Sequence[Mapping[str, Any]],
) -> tuple[list[list[Any]], list[list[Any]]]:
    scores: dict[tuple[str, str, int], list[Any]] = {}
    score_runs: dict[tuple[str, str, int], str] = {}
    errors: list[list[Any]] = []
    for run in attempts:
        for path in (run / "artifacts/canonical/query-results").glob("*.json"):
            for cutoff_key, row in read_json(path)["cutoffs"].items():
                ev = row["evaluation"]
                key = (ev["source_id"], ev["query_id"], int(cutoff_key))
                if key in scores and scores[key][3] == "succeeded":
                    continue
                scores[key] = [
                    *key,
                    ev["status"],
                    ev["primary_metric_name"],
                    ev["primary_metric_value"],
                ]
                score_runs[key] = run.name
                if row.get("error"):
                    errors.append(
                        [
                            run.name,
                            ev["source_id"],
                            f"{ev['query_id']} @ {cutoff_key}",
                            row.get("error_class"),
                            public_error(row["error"]),
                        ]
                    )
    for job in reversed(jobs):
        if job["kind"] != "query_eval":
            continue
        for depth in _CANONICAL_DEPTHS:
            key = (job["source"], job["query"], depth)
            if key not in scores:
                state = "missing_artifact" if job["status"] == "succeeded" else job["status"]
                scores[key] = [*key, state, None, None]
                score_runs[key] = job["run"]
    cutoffs = [row + [score_runs[key]] for key, row in sorted(scores.items())]
    return cutoffs, errors


def _build_cutoff_and_source_summaries(
    sources: Sequence[str],
    cutoffs: Sequence[list[Any]],
    stages_final: Mapping[str, Mapping[str, Mapping[str, Any]]],
) -> tuple[list[list[Any]], dict[str, dict[str, Any]]]:
    cutoff_summary: list[list[Any]] = []
    for source in sorted(sources):
        for depth in _CANONICAL_DEPTHS:
            scheduled = [r for r in cutoffs if r[0] == source and r[2] == depth]
            by_metric: dict[str, list[float]] = defaultdict(list)
            for row in scheduled:
                if row[3] == "succeeded" and row[5] is not None:
                    by_metric[row[4]].append(float(row[5]))
            if not by_metric:
                cutoff_summary.append([source, depth, None, 0, len(scheduled), None])
            for metric_name, vals in sorted(by_metric.items()):
                cutoff_summary.append(
                    [source, depth, metric_name, len(vals), len(scheduled), sum(vals) / len(vals)]
                )

    source_summary: dict[str, dict[str, Any]] = {}
    for src in sources:
        non_embed = [c for stg, c in stages_final.get(src, {}).items() if stg != "embedding"]
        vec = stages_final.get(src, {}).get("embedding", {"hits": 0, "lookups": 0})
        metric_keys = (
            "requests",
            "upstream",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "hits",
            "lookups",
            "unknown_usage",
        )
        values: dict[str, Any] = {key: sum(c.get(key, 0) for c in non_embed) for key in metric_keys}
        values["score_status"] = dict(Counter(row[3] for row in cutoffs if row[0] == src))
        values["vector_hits"] = vec.get("hits", 0)
        values["vector_lookups"] = vec.get("lookups", 0)
        source_summary[src] = values
    return cutoff_summary, source_summary


def build_daily_metrics_snapshot(
    root: str | Path,
    *,
    include: Sequence[str | Path] = (),
    job_loader: JobLoader | None = None,
) -> dict[str, Any]:
    """Build a structured daily metrics snapshot from run directories without SQLite imports."""
    root_path = Path(root)
    attempts = [root_path, *(Path(item) for item in include)]
    if len({p.resolve() for p in attempts}) != len(attempts):
        raise ValueError("Duplicate run in the report")
    if include:
        for filename in ("mini8-selection-manifest.json", "cache-deployment.json"):
            reference = read_json(root_path / filename)
            if any(read_json(run / filename) != reference for run in attempts[1:]):
                raise ValueError(f"Incompatible sample or model configuration: {filename}")

    sources = read_json(root_path / "mini8-selection-manifest.json")["sources"]
    by_history, lengths = _collect_canonical_lengths(root_path)
    cache_agg = CacheAggregation.for_sources(sources)

    jobs: list[dict[str, Any]] = []
    errors: list[list[Any]] = []
    wire: Counter[str] = Counter()
    prior_outputs: dict[str, set[str]] = defaultdict(set)
    replay_check: Counter[str] = Counter()

    for run in attempts:
        run_jobs = job_loader(run) if job_loader is not None else ()
        run_outputs: dict[str, set[str]] = defaultdict(set)
        for job_row in run_jobs:
            src = by_history[str(job_row["history_id"])]
            entry, job_errors, job_wire, job_outputs = _process_job_folder(
                run, root_path, job_row, src, cache_agg
            )
            jobs.append(entry)
            errors.extend(job_errors)
            wire.update(job_wire)
            for req_hash, out_hashes in job_outputs.items():
                if req_hash in prior_outputs:
                    replay_check["matched_prior_request"] += 1
                    replay_check["matched_prior_assistant_text"] += int(
                        bool(out_hashes & prior_outputs[req_hash])
                    )
                run_outputs[req_hash].update(out_hashes)
        for req_hash, out_hashes in run_outputs.items():
            prior_outputs[req_hash].update(out_hashes)

    for src, prompt_lens in cache_agg.prompt_lengths_by_source.items():
        lengths[src]["LLM 请求输入（prompt tokens）"].extend(prompt_lens)

    stages_final, phases_final = cache_agg.finalize()
    dist_names = (
        "LLM 请求输入（prompt tokens）",
        "历史事件正文（字符）",
        "完整历史正文总长（字符）",
        "问题正文（字符）",
    )
    dists = {
        src: {name: percentile_distribution(lengths[src][name]) for name in dist_names}
        for src in sorted(sources)
    }

    cutoffs, cutoff_errors = _collect_cutoff_scores(attempts, jobs)
    errors.extend(cutoff_errors)
    status_counts = dict(Counter(row[3] for row in cutoffs))
    cutoff_summary, source_summary = _build_cutoff_and_source_summaries(
        list(sources), cutoffs, stages_final
    )

    return {
        "generated_at": now_iso(),
        "run": read_json(root_path / "mini8-run.json"),
        "attempts": [r.name for r in attempts],
        "attempt_metadata": [
            {
                "directory": os.path.relpath(r, root_path),
                "identity": read_json(r / "mini8-run.json"),
                "config": (
                    read_json(r / "cache-deployment.json")
                    if (r / "cache-deployment.json").is_file()
                    else {}
                ),
            }
            for r in attempts
        ],
        "status_counts": status_counts,
        "cross_run_replay": dict(replay_check),
        "score_by_cutoff": cutoff_summary,
        "cache_by_phase": phases_final,
        "wire_audit": dict(wire),
        "datasets": source_summary,
        "stages": stages_final,
        "input_distributions": dists,
        "jobs": jobs,
        "errors": errors,
        "scores": cutoffs,
    }


def write_daily_metrics_report(
    root: str | Path,
    *,
    include: Sequence[str | Path] = (),
    job_loader: JobLoader | None = None,
) -> dict[str, Any]:
    """Compute and atomically persist daily-metrics.json and daily-report.html."""
    root_path = Path(root)
    snapshot = build_daily_metrics_snapshot(root_path, include=include, job_loader=job_loader)
    json_name, html_name = (
        ("campaign-metrics.json", "campaign-report.html")
        if include
        else ("daily-metrics.json", "daily-report.html")
    )
    atomic_write_json(root_path / json_name, snapshot)

    summary_rows = [
        [
            name,
            str(ds["score_status"]),
            ds["requests"],
            ds["upstream"],
            ds["prompt_tokens"],
            ds["completion_tokens"],
            ds["total_tokens"],
            f"{ds['hits']} / {ds['lookups']}",
            f"{ds['vector_hits']} / {ds['vector_lookups']}",
        ]
        for name, ds in sorted(snapshot["datasets"].items())
    ]
    html = "\n".join(
        [
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
            "<title>Agent Memory Daily Metrics</title><main>",
            f"<h1>Agent Memory Daily Metrics — {escape(root_path.name)}</h1>",
            (
                f"<p>{escape(str(snapshot['generated_at']))} · "
                f"状态 {escape(str(snapshot['status_counts']))}</p>"
            ),
            render_html_table(
                [
                    "评测集",
                    "评分状态",
                    "LLM 调用",
                    "LLM 实发",
                    "输入 token",
                    "输出 token",
                    "总 token",
                    "LLM 命中 / 查库",
                    "向量命中 / 查库",
                ],
                summary_rows,
            ),
            "</main></html>\n",
        ]
    )
    atomic_write_text(root_path / html_name, html)
    return snapshot


__all__ = [
    "JobLoader",
    "build_daily_metrics_snapshot",
    "format_local_time",
    "iter_jsonl",
    "percentile_distribution",
    "public_error",
    "read_json",
    "render_html_table",
    "write_daily_metrics_report",
]
