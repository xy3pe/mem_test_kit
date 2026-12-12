"""Offline multi-system competitor comparison builder and HTML renderer."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text, ensure_readable_dir
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.metrics.latency_stats import compute_distribution as distribution
from mem_eval_workbench.reporting.competitor_report_html import (
    DATASETS,
    K_VALUES,
    PHASES,
    SYSTEMS,
    redact_ssn,
    render_competitor_report_html,
)
from mem_eval_workbench.reporting.theme import sanitize_json_value

NATIVE_PHASE = {
    "extract": "history",
    "dedup.single": "history",
    "dedup.batch": "history",
    "merge": "history",
    "query_rewrite": "retrieval",
    "answer": "answer",
    "judge": "judge",
}
USAGE_FIELDS = (
    "requests",
    "upstream",
    "hits",
    "lookups",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "unknown_usage",
    "errors",
)


@dataclass(frozen=True)
class CompetitorComparisonPaths:
    """Explicit input directories for offline competitor comparison collection."""

    frozen_dir: Path
    agent_dir: Path
    competitors_dir: Path


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def _fresh_counter() -> Counter[str]:
    return Counter({field: 0 for field in USAGE_FIELDS})


def _make_outcome(judge: Mapping[str, Any], answer: str, actual_k: int) -> dict[str, Any]:
    return {
        "status": "succeeded",
        "answer": redact_ssn(answer),
        "rationale": redact_ssn(str(judge.get("rationale") or "")),
        "metric": judge["primary_metric_name"],
        "score": judge["primary_metric_value"],
        "passed": judge["passed"],
        "actual_k": int(actual_k),
    }


def summarize_quality(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize binary accuracy and BEAM rubric mean over question outcome rows."""
    valid = [r for r in rows if r.get("status") == "succeeded"]
    binary = [r["passed"] for r in valid if r.get("passed") is not None]
    rubric = [r["score"] for r in valid if r.get("metric") == "beam_rubric_mean"]
    if len(binary) + len(rubric) != len(valid):
        raise ValueError(
            "Succeeded rows must be partitioned cleanly between binary and beam_rubric_mean"
        )
    return {
        "succeeded": len(valid),
        "planned": len(rows),
        "binary_correct": sum(1 for item in binary if item),
        "binary_count": len(binary),
        "beam_mean": (sum(rubric) / len(rubric)) if rubric else None,
        "beam_count": len(rubric),
    }


def _collect_agent_system(
    agent_dir: Path,
    selection: str,
    by_id: Mapping[str, dict[str, Any]],
) -> tuple[
    dict[str, Any],
    dict[str, dict[str, Counter[str]]],
    dict[str, Counter[str]],
    dict[str, Any],
    dict[str, Any],
]:
    phases = {s: {p: _fresh_counter() for p in PHASES} for s in DATASETS}
    vectors = {s: _fresh_counter() for s in DATASETS}
    raw = _read_json(agent_dir / "daily-metrics.json")
    manifest = _read_json(agent_dir / "mini8-selection-manifest.json")
    if manifest.get("selection_digest") != selection:
        raise ValueError("Agent selection digest mismatch against frozen comparison manifest")
    for src, stages in raw["stages"].items():
        for name, row in stages.items():
            bucket = vectors[src] if name == "embedding" else phases[src][NATIVE_PHASE[name]]
            bucket.update({field: row[field] for field in USAGE_FIELDS})
    for path in (agent_dir / "artifacts/canonical/query-results").glob("*.json"):
        for depth, item in _read_json(path)["cutoffs"].items():
            ev = item["evaluation"]
            if (
                ev["status"] != "succeeded"
                or ev["primary_metric_value"] != item["judge"]["primary_metric_value"]
            ):
                raise ValueError(f"Inconsistent agent evaluation record in {path}")
            out = by_id[ev["query_id"]]["results"][SYSTEMS[0]]
            depth_i = int(depth)
            if depth_i in out:
                raise ValueError(f"Duplicate cutoff {depth_i} for query {ev['query_id']}")
            out[depth_i] = _make_outcome(
                item["judge"],
                item["answer"]["answer"],
                ev["metrics"]["retrieved_context_count"],
            )
    input_stats = {
        s: raw["input_distributions"][s]["LLM 请求输入（prompt tokens）"] for s in DATASETS
    }
    identity = {"selection": selection, "run": agent_dir.name}
    return identity, phases, vectors, input_stats, dict(raw["wire_audit"])


def _ingest_competitor_score_logs(
    result_path: Path,
    src: str,
    model_name: str,
    accumulators: tuple[dict[str, dict[str, Counter[str]]], dict[str, list[int]], Counter[str]],
) -> None:
    phases, lengths, audit = accumulators
    for ev in _iter_jsonl(result_path.with_name("cache-events.jsonl")):
        counter = phases[src][ev["stage"]]
        counter["requests"] += 1
        for field in ("upstream", "hits", "lookups"):
            counter[field] += ev.get(field, 0)
        counter["errors"] += int(ev["status"] != 200)
        if isinstance(ev.get("prompt_length"), int):
            lengths[src].append(ev["prompt_length"])
        if ev.get("upstream"):
            usage = ev.get("usage", {})
            missing = "prompt_tokens" not in usage or "completion_tokens" not in usage
            counter["unknown_usage"] += int(missing)
            for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
                counter[field] += usage.get(field, 0)
    for ev in _iter_jsonl(result_path.with_name("api_audit.jsonl")):
        if ev.get("status") != "success":
            continue
        if ev.get("model") != model_name:
            raise ValueError(f"Model mismatch in {result_path}: {ev.get('model')} != {model_name}")
        audit["successful_calls"] += 1
        audit["max_tokens_65536"] += int(ev.get("max_tokens") == 65536)
        detail = (ev.get("usage") or {}).get("completion_tokens_details") or {}
        audit["calls_with_reasoning_usage"] += int("reasoning_tokens" in detail)
        audit["reported_reasoning_tokens"] += detail.get("reasoning_tokens", 0)


def _ingest_competitor_embeddings(folder: Path, vectors: dict[str, Counter[str]]) -> None:
    for ev in _iter_jsonl(folder / "embedding.jsonl"):
        counter = vectors[ev["source"]]
        counter["upstream"] += 1
        counter["requests"] += 1
        counter["errors"] += int(ev["status"] != 200)
        usage = ev.get("usage") or {}
        counter["unknown_usage"] += int("total_tokens" not in usage)
        counter["total_tokens"] += usage.get("total_tokens", 0)
        counter["prompt_tokens"] += usage.get("prompt_tokens", 0)
        counter[f"{ev['stage']}_requests"] += 1
        counter[f"{ev['stage']}_tokens"] += usage.get("total_tokens", 0)


def _collect_competitor_system(
    folder: Path,
    system: str,
    context: Mapping[str, Any],
) -> tuple[
    dict[str, Any],
    dict[str, dict[str, Counter[str]]],
    dict[str, Counter[str]],
    dict[str, Any],
    Counter[str],
    list[dict[str, Any]],
    dict[str, int],
]:
    selection = context["selection"]
    expected_history = context["expected_history"]
    deployment = context["deployment"]
    by_id = context["by_id"]

    phases = {s: {p: _fresh_counter() for p in PHASES} for s in DATASETS}
    vectors = {s: _fresh_counter() for s in DATASETS}
    lengths: dict[str, list[int]] = defaultdict(list)
    identity = _read_json(folder / "identity.json")
    if identity.get("selection") != selection or list(K_VALUES) != identity.get("cutoffs"):
        raise ValueError(f"Competitor {system} identity does not match selection/cutoffs")
    hist = [_read_json(p) for p in sorted(folder.glob("history-*.json"))]
    completed_hist = {h["history"]: h.get("events") for h in hist if h.get("status") == "complete"}
    if completed_hist != expected_history:
        raise ValueError(f"Competitor {system} completed histories do not match expected histories")
    evidence: dict[str, int] = {}
    for path in folder.glob("evidence-*.json"):
        item = _read_json(path)
        if item.get("status") != "complete":
            raise ValueError(f"Incomplete evidence artifact {path}")
        evidence[item["query"]] = len(item["hits"])
    if set(evidence) != set(by_id):
        raise ValueError(f"Competitor {system} evidence set mismatch")

    audit: Counter[str] = Counter()
    for path in folder.glob("scores/*/*/result.json"):
        row = _read_json(path)
        src, depth, qid = row["source"], row["depth"], row["query"]
        if by_id[qid]["source"] != src or depth in by_id[qid]["results"][system]:
            raise ValueError(f"Invalid or duplicate result row in {path}")
        if row["status"] == "succeeded":
            if row["actual_k"] != min(depth, evidence[qid]):
                raise ValueError(f"Unexpected actual_k in {path}")
            by_id[qid]["results"][system][depth] = _make_outcome(
                row["judge"], row["answer"], row["actual_k"]
            )
        else:
            by_id[qid]["results"][system][depth] = {
                k: row.get(k) for k in ("status", "error", "actual_k")
            }
        _ingest_competitor_score_logs(path, src, deployment["model"], (phases, lengths, audit))
    _ingest_competitor_embeddings(folder, vectors)
    input_stats = {s: distribution(lengths[s]) for s in DATASETS}
    return identity, phases, vectors, input_stats, audit, hist, evidence


def _quality_by_dataset(questions: list[dict[str, Any]], system: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for src in DATASETS:
        src_rows: list[dict[str, Any]] = []
        for q in questions:
            if q["source"] == src:
                src_rows.extend(q["results"][system][k] for k in K_VALUES)
        result[src] = summarize_quality(src_rows)
    return result


def collect_competitor_comparison(paths: CompetitorComparisonPaths) -> dict[str, Any]:
    """Collect sealed mini-benchmark results across Agent Memory and competitors."""
    old = _read_json(paths.frozen_dir / "warm-cache-comparison.json")
    deployment = _read_json(paths.frozen_dir / "cache-deployment.json")
    if deployment != _read_json(paths.agent_dir / "cache-deployment.json"):
        raise ValueError("Frozen and agent cache deployments do not match")
    selection = old["selection_digest"]
    expected_history: dict[str, int] = {}
    for path in (paths.frozen_dir / "artifacts/canonical/histories").glob("*.json"):
        history_doc = _read_json(path)["history"]
        expected_history[history_doc["history_id"]] = len(history_doc["events"])
    questions = [{k: v for k, v in q.items() if k != "cutoffs"} for q in old["questions"]]
    by_id = {q["query"]: q for q in questions}
    for q in questions:
        q["results"] = {system: {} for system in SYSTEMS}
    expected_pairs = {(qid, k) for qid in by_id for k in K_VALUES}

    systems: dict[str, Any] = {}
    ctx = {
        "selection": selection,
        "expected_history": expected_history,
        "deployment": deployment,
        "by_id": by_id,
    }
    for system in SYSTEMS:
        hist: list[dict[str, Any]] = []
        evidence: dict[str, int] = {}
        if system == SYSTEMS[0]:
            identity, phases, vectors, input_stats, audit = _collect_agent_system(
                paths.agent_dir, selection, by_id
            )
        else:
            identity, phases, vectors, input_stats, audit, hist, evidence = (
                _collect_competitor_system(paths.competitors_dir / system, system, ctx)
            )
        if {(q["query"], k) for q in questions for k in q["results"][system]} != expected_pairs:
            raise ValueError(f"Incomplete (query, cutoff) coverage for {system}")
        if not (
            audit["successful_calls"]
            == audit["max_tokens_65536"]
            == audit["calls_with_reasoning_usage"]
        ):
            raise ValueError(f"Audit contract violation for {system}")
        if audit.get("reported_reasoning_tokens", 0) != 0:
            raise ValueError(f"Non-zero reasoning tokens reported for {system}")
        totals = _fresh_counter()
        for dataset_phases in phases.values():
            for counter in dataset_phases.values():
                totals.update(counter)
        rows = [q["results"][system][k] for q in questions for k in K_VALUES]
        systems[system] = {
            "identity": identity,
            "llm": dict(totals),
            "by_dataset_phase": {
                s: {p: dict(c) for p, c in pm.items()} for s, pm in phases.items()
            },
            "embedding": {s: dict(c) for s, c in vectors.items()},
            "prompt_lengths": input_stats,
            "quality": summarize_quality(rows),
            "audit": dict(audit),
            "quality_by_k": {
                k: summarize_quality([q["results"][system][k] for q in questions]) for k in K_VALUES
            },
            "quality_by_dataset": _quality_by_dataset(questions, system),
            "completed_histories": hist,
            "returned_evidence": evidence,
        }
    return {
        "schema_version": 1,
        "generated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "selection_digest": selection,
        "history_events": expected_history,
        "llm_configuration": {
            k: deployment[k] for k in ("endpoint", "model", "max_tokens", "thinking")
        },
        "temperature": 0,
        "systems": systems,
        "questions": questions,
    }


def write_competitor_comparison(
    data: Mapping[str, Any],
    out_dir: str | Path,
    *,
    agent_report_href: str | None = None,
    frozen_report_href: str | None = None,
) -> dict[str, str]:
    """Write competitor comparison JSON and HTML atomically with 0o644 permissions."""
    root = Path(out_dir).resolve()
    ensure_readable_dir(root)
    json_path = root / "competition-metrics.json"
    html_path = root / "competition-report.html"
    atomic_write_text(
        json_path,
        json.dumps(sanitize_json_value(data), ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        mode=0o644,
    )
    atomic_write_text(
        html_path,
        render_competitor_report_html(
            data,
            agent_report_href=agent_report_href,
            frozen_report_href=frozen_report_href,
        ),
        mode=0o644,
    )
    return {"json_path": str(json_path), "html_path": str(html_path)}
