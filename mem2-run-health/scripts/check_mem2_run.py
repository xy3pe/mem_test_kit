#!/usr/bin/env python3
"""Build a one-shot, read-only Mem2 LongMemEval run health report."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any


DEFAULT_HOST = "mem2-lme"
DEFAULT_KIT = "/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit"

REMOTE_SCRIPT = r'''#!/usr/bin/env python3
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}


def parse_env(path):
    values = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not match:
            continue
        key, value = match.groups()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def fetch_metrics(port, timeout=3.0):
    try:
        with urlopen(f"http://127.0.0.1:{port}/metrics", timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8")), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def elapsed_seconds(text):
    parts = text.split(":")
    if len(parts) == 4 and "-" in parts[0]:
        days, hours = parts[0].split("-")
        return int(days) * 86400 + int(hours) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    try:
        return int(text)
    except ValueError:
        return 0


def iso_timestamp(timestamp):
    return datetime.fromtimestamp(timestamp).isoformat(timespec="seconds")


def key_pool_summary(pool):
    if not isinstance(pool, dict):
        return None
    keys = pool.get("keys") or []
    states = Counter(str(item.get("state")) for item in keys if isinstance(item, dict))
    return {
        "total": int(pool.get("total") or 0),
        "active": int(pool.get("active") or 0),
        "cooling": int(pool.get("cooling") or 0),
        "quota_exceeded": int(pool.get("quota_exceeded") or 0),
        "probing": int(pool.get("probing") or 0),
        "exhausted": int(pool.get("exhausted") or 0),
        "permission_denied": int(pool.get("permission_denied") or 0),
        "draining": int(pool.get("draining") or 0),
        "removed_total": int(pool.get("removed_total") or 0),
        "inflight": sum(int(item.get("inflight") or 0) for item in keys if isinstance(item, dict)),
        "states": dict(states),
    }


def audit_window_offset(path, cutoff):
    """Return a byte offset that precedes the first audit row in the window."""
    size = path.stat().st_size
    low, high = 0, size
    while high - low > 4096:
        middle = (low + high) // 2
        with path.open("rb") as handle:
            handle.seek(middle)
            handle.readline()
            line = handle.readline()
            if not line:
                high = middle
                continue
            try:
                timestamp = json.loads(line).get("timestamp")
            except (json.JSONDecodeError, UnicodeDecodeError):
                high = middle
                continue
            if not isinstance(timestamp, (int, float)) or timestamp < cutoff:
                low = handle.tell()
            else:
                high = middle
    return low


def main():
    kit = Path(sys.argv[1])
    window_hours = float(sys.argv[2])
    window_seconds = window_hours * 3600
    now = time.time()
    cutoff = now - window_seconds
    collected_at = datetime.now().isoformat(timespec="seconds")
    state_path = kit / "work" / "nightly" / "state.json"
    state = read_json(state_path)
    if not isinstance(state, dict) or "_error" in state:
        print(json.dumps({
            "collected_at": collected_at,
            "ok": False,
            "error": "state_unavailable",
            "state_path": str(state_path),
            "state_error": state.get("_error") if isinstance(state, dict) else str(state),
        }, ensure_ascii=True))
        return 2

    result = Path(state.get("result") or "")
    deploy = Path(state.get("deploy") or "")
    run_env_path = deploy / "runtime_tools_nightly_lme500" / "run.env"
    run_env = parse_env(run_env_path) if run_env_path.exists() else {}
    summary_path = result / "runtime" / "stage_summary.json"
    summary = read_json(summary_path) if summary_path.exists() else {}
    summary_ready = isinstance(summary, dict) and "_error" not in summary

    target_samples = len(summary.get("target_samples") or [])
    if not target_samples:
        target_samples = (
            int(summary.get("valid") or 0)
            + len(summary.get("failed") or [])
            + len(summary.get("invalid") or [])
            + len(summary.get("missing") or [])
        )

    progress = {
        "status": state.get("status"),
        "commit": state.get("commit"),
        "result": str(result),
        "deploy": str(deploy),
        "target_samples": target_samples,
        "valid": int(summary.get("valid") or 0),
        "failed": len(summary.get("failed") or []),
        "invalid": len(summary.get("invalid") or []),
        "missing": len(summary.get("missing") or []),
        "failed_samples": summary.get("failed") or [],
        "summary_ready": summary_ready,
    }
    scheduler = {
        "available": False,
        "state": None,
        "terminal": None,
        "queued": 0,
        "running": 0,
        "succeeded": 0,
        "failed": 0,
        "blocked": 0,
        "cancelled": 0,
        "max_workers": int(state.get("scheduler_max_workers") or 0),
    }
    run_store = result / "runtime" / "run_store.sqlite3"
    run_id = str(state.get("run_id") or "")
    if run_id and run_store.is_file():
        try:
            connection = sqlite3.connect(
                f"file:{run_store}?mode=ro", uri=True, timeout=5
            )
            try:
                row = connection.execute(
                    "SELECT state, max_workers FROM run_schedules WHERE run_id=?", (run_id,)
                ).fetchone()
                if row is not None:
                    scheduler.update(state=row[0], max_workers=int(row[1]))
                    for status, count in connection.execute(
                        "SELECT status, COUNT(*) FROM scheduler_jobs WHERE run_id=? GROUP BY status",
                        (run_id,),
                    ):
                        if status in scheduler:
                            scheduler[status] = int(count)
                    scheduler["terminal"] = (
                        scheduler["running"] == 0
                        and (
                            scheduler["state"] == "cancelled"
                            or (
                                scheduler["state"] == "draining"
                                and scheduler["queued"] == 0
                            )
                        )
                    )
                    scheduler["available"] = True
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as exc:
            scheduler["error"] = f"{type(exc).__name__}: {exc}"
    progress["scheduler"] = scheduler
    if summary_ready:
        for cutoff_value in (10, 20, 50):
            progress[f"correct_at_{cutoff_value}"] = summary.get(f"correct_at_{cutoff_value}")
            accuracy = summary.get(f"accuracy_at_{cutoff_value}")
            progress[f"accuracy_at_{cutoff_value}"] = accuracy
        progress["top50_by_question_type"] = {
            name: {
                "valid": values.get("valid"),
                "correct_at_50": values.get("correct_at_50"),
                "accuracy_at_50": values.get("accuracy_at_50"),
            }
            for name, values in (summary.get("by_question_type") or {}).items()
        }
        retrieval = summary.get("memory_retrieval_e2e_wall_ms") or {}
        progress["memory_retrieval_e2e_wall_ms"] = {
            key: retrieval.get(key)
            for key in ("count", "avg", "p50", "p95", "p99", "min", "max")
        }

    complete_marker = result / "EXPERIMENT_COMPLETE"
    method_markers = (
        result / "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE",
        result / "LONGMEMEVAL_FIXED_CONTEXT_REPLAY_COMPLETE",
    )
    experiment_complete = complete_marker.exists()
    method_complete = any(path.exists() for path in method_markers)
    experiment_failed = (result / "EXPERIMENT_FAILED").exists()
    progress["gate"] = (
        "PASS"
        if experiment_complete and method_complete and not experiment_failed
        else "NOT_FINAL"
    )
    progress["experiment_complete"] = experiment_complete
    progress["method_complete"] = method_complete
    progress["experiment_failed"] = experiment_failed

    latest_completion = None
    recent_results = []
    for path in result.glob("samples/s*/attempt*/result.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        sample_match = re.search(r"/samples/s(\d+)/attempt", str(path))
        sample = int(sample_match.group(1)) if sample_match else None
        if latest_completion is None or mtime > latest_completion[0]:
            latest_completion = (mtime, str(path))
        if mtime >= now - 24 * 3600 and sample is not None:
            recent_results.append((mtime, sample))
    completions = {}
    for hours in (6, 12, 24):
        boundary = now - hours * 3600
        completions[f"last_{hours}h_unique_samples"] = len(
            {sample for mtime, sample in recent_results if mtime >= boundary}
        )
    if latest_completion:
        completions["latest"] = iso_timestamp(latest_completion[0])
        completions["latest_path"] = latest_completion[1]
        completions["latest_age_seconds"] = max(0, int(now - latest_completion[0]))

    process_error = None
    active_workers = 0
    scheduler_worker_processes = 0
    active_samples = []
    oldest_worker_elapsed = None
    try:
        process_output = subprocess.run(
            ["ps", "-eo", "pid=,etime=,args="],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        result_text = str(result)
        for line in process_output.splitlines():
            if result_text not in line:
                continue
            if "run_e2e_eval.py" in line:
                active_workers += 1
                fields = line.strip().split(None, 2)
                elapsed = elapsed_seconds(fields[1]) if len(fields) >= 3 else 0
                if oldest_worker_elapsed is None or elapsed > oldest_worker_elapsed:
                    oldest_worker_elapsed = elapsed
                sample_match = re.search(r"/samples/s(\d+)/attempt(\d+)/", line)
                if sample_match:
                    active_samples.append(
                        {
                            "sample": int(sample_match.group(1)),
                            "attempt": int(sample_match.group(2)),
                            "elapsed_seconds": elapsed,
                        }
                    )
            elif "scheduler_worker.py" in line:
                scheduler_worker_processes += 1
    except Exception as exc:
        process_error = f"{type(exc).__name__}: {exc}"

    active_samples.sort(key=lambda item: item["elapsed_seconds"], reverse=True)
    workers = {
        "active_eval_workers": active_workers,
        "scheduler_worker_processes": scheduler_worker_processes,
        "retrying_samples": sorted(
            item["sample"] for item in active_samples if item["attempt"] > 1
        ),
        "active_sample_count": len(active_samples),
        "oldest_worker_elapsed_seconds": oldest_worker_elapsed,
        "oldest_active_samples": active_samples[:5],
        "process_error": process_error,
    }

    llm_port = run_env.get("QA_CHAT_PORT") or run_env.get("EXTRACT_CHAT_PORT")
    bge_port = run_env.get("BGE_PORT")
    llm_metrics, llm_metrics_error = (
        fetch_metrics(int(llm_port)) if llm_port else (None, "run.env has no chat port")
    )
    bge_metrics, bge_metrics_error = (
        fetch_metrics(int(bge_port)) if bge_port else (None, "run.env has no BGE port")
    )

    llm = {
        "available": llm_metrics is not None,
        "port": int(llm_port) if llm_port else None,
        "error": llm_metrics_error,
        "logical_requests_cumulative": llm_metrics.get("logical_requests") if llm_metrics else None,
        "upstream_attempts_cumulative": llm_metrics.get("upstream_attempts") if llm_metrics else None,
        "transient_retries_cumulative": llm_metrics.get("transient_retries") if llm_metrics else None,
        "empty_retries_cumulative": llm_metrics.get("empty_retries") if llm_metrics else None,
        "concurrency": llm_metrics.get("concurrency") if llm_metrics else None,
        "key_pool": key_pool_summary(llm_metrics.get("key_pool")) if llm_metrics else None,
        "rotation": llm_metrics.get("rotation") if llm_metrics else None,
        "probe": llm_metrics.get("probe") if llm_metrics else None,
        "config": llm_metrics.get("config") if llm_metrics else None,
    }

    bge = {
        "available": bge_metrics is not None,
        "port": int(bge_port) if bge_port else None,
        "error": bge_metrics_error,
        "requests_cumulative": bge_metrics.get("requests") if bge_metrics else None,
        "successes_cumulative": bge_metrics.get("successes") if bge_metrics else None,
        "failures_cumulative": bge_metrics.get("failures") if bge_metrics else None,
        "upstream_429_cumulative": bge_metrics.get("upstream_429") if bge_metrics else None,
        "concurrency": bge_metrics.get("concurrency") if bge_metrics else None,
        "key_pool": key_pool_summary(bge_metrics.get("key_pool")) if bge_metrics else None,
        "rate_limit": bge_metrics.get("rate_limit") if bge_metrics else None,
        "config": bge_metrics.get("config") if bge_metrics else None,
    }

    audit_path = result / "runtime" / "unified_chat_audit.jsonl"
    audit = {
        "path": str(audit_path),
        "exists": audit_path.exists(),
        "records": 0,
        "final_records": 0,
        "upstream_attempts": 0,
        "extra_upstream_attempts": 0,
        "multiple_attempt_records": 0,
        "statuses": {},
        "categories": {},
        "events": {},
        "first_timestamp": None,
        "last_timestamp": None,
        "last_age_seconds": None,
        "malformed_records": 0,
    }
    statuses = Counter()
    categories = Counter()
    events = Counter()
    first_timestamp = None
    last_timestamp = None
    if audit_path.exists():
        try:
            window_offset = audit_window_offset(audit_path, cutoff)
            with audit_path.open("rb") as handle:
                handle.seek(window_offset)
                for line in handle:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        audit["malformed_records"] += 1
                        continue
                    timestamp = row.get("timestamp")
                    if not isinstance(timestamp, (int, float)) or timestamp < cutoff:
                        continue
                    audit["records"] += 1
                    first_timestamp = timestamp if first_timestamp is None else first_timestamp
                    last_timestamp = timestamp
                    event = row.get("event")
                    if event is not None:
                        events[str(event)] += 1
                        continue
                    if row.get("status") is None:
                        continue
                    audit["final_records"] += 1
                    attempts = int(row.get("upstream_attempts") or 1)
                    audit["upstream_attempts"] += attempts
                    audit["extra_upstream_attempts"] += max(0, attempts - 1)
                    if attempts > 1:
                        audit["multiple_attempt_records"] += 1
                    statuses[str(row.get("status"))] += 1
                    categories[str(row.get("category"))] += 1
        except OSError as exc:
            audit["error"] = f"{type(exc).__name__}: {exc}"
        audit["statuses"] = dict(statuses)
        audit["categories"] = dict(categories)
        audit["events"] = dict(events)
        if first_timestamp is not None:
            audit["first_timestamp"] = iso_timestamp(first_timestamp)
            audit["last_timestamp"] = iso_timestamp(last_timestamp)
            audit["last_age_seconds"] = max(0, int(now - last_timestamp))

    api_errors = Counter()
    business_retry_records = 0
    business_parse_error_indicators = 0
    business_log_files_scanned = 0
    timestamp_pattern = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
    parse_terms = (
        "jsondecodeerror",
        "json.decoder",
        "invalid json",
        "failed to parse",
        "parsing failed",
        "parse response",
    )
    cutoff_text = datetime.fromtimestamp(cutoff).strftime("%Y-%m-%d %H:%M:%S")

    def inspect_business_log(path):
        chunk = 262144
        while True:
            size = path.stat().st_size
            offset = max(0, size - chunk)
            file_errors = Counter()
            file_retries = 0
            file_parse_indicators = 0
            found_before_cutoff = False
            with path.open("rb") as handle:
                handle.seek(offset)
                if offset:
                    handle.readline()
                for raw_line in handle:
                    line = raw_line.decode("utf-8", errors="replace")
                    match = timestamp_pattern.match(line)
                    if not match:
                        continue
                    if match.group(1) < cutoff_text:
                        found_before_cutoff = True
                        continue
                    if "OpenAILLM: API error" in line:
                        status_match = re.search(r"Error code: (\d+)", line)
                        if status_match:
                            file_errors[status_match.group(1)] += 1
                    if "LLM call failed" in line and "retrying" in line:
                        file_retries += 1
                    lowered = line.lower()
                    if any(term in lowered for term in parse_terms):
                        if "content=" not in lowered and "candidate" not in lowered and "built unit" not in lowered:
                            file_parse_indicators += 1
            if found_before_cutoff or offset == 0:
                return file_errors, file_retries, file_parse_indicators
            chunk *= 4

    for log_path in result.glob("samples/s*/attempt*/run.log"):
        try:
            if log_path.stat().st_mtime < cutoff:
                continue
            business_log_files_scanned += 1
            file_errors, file_retries, file_parse_indicators = inspect_business_log(log_path)
            api_errors.update(file_errors)
            business_retry_records += file_retries
            business_parse_error_indicators += file_parse_indicators
        except OSError:
            continue

    terminal_requests = api_errors.get("502", 0) + api_errors.get("503", 0)
    exact_upstream = terminal_requests == 0
    business_requests = audit["final_records"] + terminal_requests
    known_retry_events = (
        events.get("upstream_key_rate_limited", 0)
        + events.get("upstream_key_quota_exceeded", 0)
        + events.get("upstream_key_auth_failure", 0)
    )
    non_rate_extra = (
        audit["extra_upstream_attempts"] - known_retry_events if exact_upstream else None
    )
    empty_retries_cumulative = llm.get("empty_retries_cumulative")
    parse_retry_count = 0 if empty_retries_cumulative == 0 else None
    rolling = {
        "window_hours": window_hours,
        "window_start": iso_timestamp(cutoff),
        "business_requests": business_requests,
        "business_requests_exact": exact_upstream,
        "terminal_502_503_requests": terminal_requests,
        "upstream_attempts": audit["upstream_attempts"],
        "upstream_attempts_exact": exact_upstream,
        "extra_upstream_attempts": audit["extra_upstream_attempts"],
        "rate_limit_failures": events.get("upstream_key_rate_limited", 0),
        "quota_rotations": events.get("upstream_key_quota_exceeded", 0),
        "auth_rotations": events.get("upstream_key_auth_failure", 0),
        "non_rate_extra_attempts": non_rate_extra,
        "proxy_parse_or_empty_retries": parse_retry_count,
        "proxy_parse_retry_count_recoverable": empty_retries_cumulative == 0,
        "business_retry_records": business_retry_records,
        "business_api_errors": dict(api_errors),
        "business_parse_error_indicators": business_parse_error_indicators,
        "business_log_files_scanned": business_log_files_scanned,
    }

    if state.get("status") != "running":
        health = str(state.get("status") or "unknown")
    elif active_workers == 0:
        health = "running-state-but-no-active-workers"
    elif llm_metrics is None:
        health = "active-workers-llm-metrics-unavailable"
    elif audit["last_age_seconds"] is not None and audit["last_age_seconds"] > 1800:
        health = "active-workers-llm-audit-stale"
    else:
        health = "active"

    payload = {
        "ok": True,
        "collected_at": collected_at,
        "state_updated_at": state.get("updated_at"),
        "health": health,
        "run": progress,
        "completions": completions,
        "workers": workers,
        "llm_proxy": llm,
        "bge_proxy": bge,
        "llm_rolling": rolling,
        "llm_audit": audit,
    }
    print(json.dumps(payload, ensure_ascii=True, sort_keys=True))


if __name__ == "__main__":
    main()
'''


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=DEFAULT_HOST, help="SSH host")
    parser.add_argument("--kit", default=DEFAULT_KIT, help="remote kit root")
    parser.add_argument("--window-hours", type=float, default=24.0)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--json", action="store_true", help="print raw JSON")
    return parser.parse_args()


def format_percent(numerator: Any, denominator: Any) -> str:
    if numerator is None or not denominator:
        return "n/a"
    return f"{100 * float(numerator) / float(denominator):.2f}%"


def format_value(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


def print_report(data: dict[str, Any]) -> None:
    run = data.get("run") or {}
    completions = data.get("completions") or {}
    workers = data.get("workers") or {}
    rolling = data.get("llm_rolling") or {}
    llm = data.get("llm_proxy") or {}
    llm_concurrency = llm.get("concurrency") or {}
    llm_pool = llm.get("key_pool") or {}
    rotation = llm.get("rotation") or {}
    bge = data.get("bge_proxy") or {}
    bge_concurrency = bge.get("concurrency") or {}
    bge_pool = bge.get("key_pool") or {}

    print("=== Mem2 Run Health ===")
    print(f"collected_at={data.get('collected_at')} health={data.get('health')}")
    print(
        f"run status={run.get('status')} commit={str(run.get('commit') or '')[:8]} "
        f"gate={run.get('gate')} result={run.get('result')}"
    )
    print(
        f"progress valid={run.get('valid')}/{run.get('target_samples')} "
        f"failed={run.get('failed')} invalid={run.get('invalid')} missing={run.get('missing')}"
    )
    for cutoff in (10, 20, 50):
        print(
            f"Top{cutoff}={run.get(f'correct_at_{cutoff}')}/{run.get('valid')}="
            f"{format_percent(run.get(f'correct_at_{cutoff}'), run.get('valid'))}"
        )
    print(
        "completion latest={latest} age_seconds={age} "
        "last_6h={six} last_12h={twelve} last_24h={day}".format(
            latest=completions.get("latest"),
            age=completions.get("latest_age_seconds"),
            six=completions.get("last_6h_unique_samples"),
            twelve=completions.get("last_12h_unique_samples"),
            day=completions.get("last_24h_unique_samples"),
        )
    )
    print(
        f"workers active={workers.get('active_eval_workers')} "
        f"retrying={len(workers.get('retrying_samples') or [])} "
        f"scheduler={((run.get('scheduler') or {}).get('state'))} "
        f"terminal={((run.get('scheduler') or {}).get('terminal'))} "
        f"queued={((run.get('scheduler') or {}).get('queued'))} "
        f"running={((run.get('scheduler') or {}).get('running'))} "
        f"succeeded={((run.get('scheduler') or {}).get('succeeded'))} "
        f"failed={((run.get('scheduler') or {}).get('failed'))} "
        f"blocked={((run.get('scheduler') or {}).get('blocked'))} "
        f"oldest_elapsed_seconds={workers.get('oldest_worker_elapsed_seconds')}"
    )
    print(
        f"LLM rolling window_hours={rolling.get('window_hours')} "
        f"start={rolling.get('window_start')}"
    )
    print(
        f"LLM requests business={rolling.get('business_requests')} "
        f"exact={rolling.get('business_requests_exact')} "
        f"upstream={rolling.get('upstream_attempts')} "
        f"extra={rolling.get('extra_upstream_attempts')}"
    )
    print(
        f"LLM failures rate_limit_429={rolling.get('rate_limit_failures')} "
        f"quota={rolling.get('quota_rotations')} auth={rolling.get('auth_rotations')} "
        f"parse_or_empty={rolling.get('proxy_parse_or_empty_retries')} "
        f"parse_count_recoverable={rolling.get('proxy_parse_retry_count_recoverable')}"
    )
    print(
        f"LLM business errors={rolling.get('business_api_errors')} "
        f"retry_records={rolling.get('business_retry_records')} "
        f"parse_indicators={rolling.get('business_parse_error_indicators')} "
        f"terminal_502_503={rolling.get('terminal_502_503_requests')}"
    )
    print(
        f"LLM now concurrency={llm_concurrency.get('active')}/{llm_concurrency.get('limit')} "
        f"queued={llm_concurrency.get('queued')} keys="
        f"active={llm_pool.get('active')} cooling={llm_pool.get('cooling')} "
        f"quota={llm_pool.get('quota_exceeded')} exhausted={llm_pool.get('exhausted')}"
    )
    print(
        "LLM cumulative rotations rate_limit={rate_limit} quota={quota} auth={auth} "
        "transient={transient} empty={empty}".format(
            rate_limit=rotation.get("rate_limit_rotations"),
            quota=rotation.get("quota_rotations"),
            auth=rotation.get("auth_rotations"),
            transient=llm.get("transient_retries_cumulative"),
            empty=llm.get("empty_retries_cumulative"),
        )
    )
    print(
        f"BGE requests={bge.get('requests_cumulative')} failures={bge.get('failures_cumulative')} "
        f"429={bge.get('upstream_429_cumulative')} concurrency="
        f"{bge_concurrency.get('active')}/{bge_concurrency.get('limit')} "
        f"keys_active={bge_pool.get('active')} cooling={bge_pool.get('cooling')}"
    )
    print(f"audit last_age_seconds={format_value((data.get('llm_audit') or {}).get('last_age_seconds'))}")


def main() -> int:
    args = parse_args()
    if args.window_hours <= 0:
        raise SystemExit("--window-hours must be positive")
    remote_command = "python3 - " + shlex.quote(args.kit) + " " + shlex.quote(str(args.window_hours))
    try:
        process = subprocess.run(
            ["ssh", args.host, remote_command],
            input=REMOTE_SCRIPT,
            text=True,
            capture_output=True,
            timeout=args.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"error=ssh_timeout host={args.host} timeout={args.timeout}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error=ssh_launch_failed: {exc}", file=sys.stderr)
        return 2
    if process.returncode != 0:
        message = process.stderr.strip() or process.stdout.strip() or "unknown remote error"
        print(f"error=remote_check_failed rc={process.returncode}: {message}", file=sys.stderr)
        return process.returncode or 2
    try:
        data = json.loads(process.stdout)
    except json.JSONDecodeError as exc:
        print(f"error=invalid_remote_json: {exc}; stdout={process.stdout[:500]!r}", file=sys.stderr)
        return 2
    if not data.get("ok"):
        print(json.dumps(data, indent=2, sort_keys=True))
        return 2
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print_report(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
