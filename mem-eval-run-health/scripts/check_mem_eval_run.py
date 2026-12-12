#!/usr/bin/env python3
"""Build a one-shot, read-only Mem Eval evaluation run health report."""

from __future__ import annotations

import argparse
import json
import runpy
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_HOST = "mem2-lme"
DEFAULT_KIT = "/home/agent-memory/daily-bench/current"


def _load_remote_script() -> str:
    here = Path(__file__).resolve().parent
    helpers = str(runpy.run_path(str(here / "remote_probe_helpers.py"))["REMOTE_HELPERS"])
    body_a = str(runpy.run_path(str(here / "remote_probe_body_a.py"))["REMOTE_BODY_A"])
    body_b = str(runpy.run_path(str(here / "remote_probe_body_b.py"))["REMOTE_BODY_B"])
    return "\n".join(
        [
            "#!/usr/bin/env python3",
            helpers.lstrip("\n"),
            body_a.lstrip("\n"),
            body_b.lstrip("\n"),
            "",
        ]
    )


REMOTE_SCRIPT = _load_remote_script()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=DEFAULT_HOST, help="SSH host")
    parser.add_argument(
        "--python", default="", help="Remote interpreter path for a shared virtualenv"
    )
    parser.add_argument("--kit", default=DEFAULT_KIT, help="remote kit root")
    parser.add_argument("--window-hours", type=float, default=24.0)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--json", action="store_true", help="print raw JSON")
    parser.add_argument(
        "--config",
        default="",
        help="remote config.env selecting the run via BASE",
    )
    parser.add_argument(
        "--result",
        default="",
        help="remote result directory for a manual run without state.json",
    )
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

    print("=== Mem Eval Run Health ===")
    print(f"collected_at={data.get('collected_at')} health={data.get('health')}")
    print(
        f"run status={run.get('status')} commit={str(run.get('commit') or '')[:8]} "
        f"gate={run.get('gate')} result={run.get('result')}"
    )
    evaluation_jobs = run.get("evaluation_jobs") or {}
    if evaluation_jobs.get("available"):
        print(f"evaluation jobs={json.dumps(evaluation_jobs.get('by_kind') or {}, sort_keys=True)}")
        failed_jobs = evaluation_jobs.get("failed_jobs") or []
        if failed_jobs:
            print(
                "failed histories="
                + ",".join(str(item.get("history_id") or "") for item in failed_jobs)
            )
    else:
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
    turn_progress = workers.get("canonical_turn_progress") or {}
    if turn_progress.get("workers"):
        print(
            f"canonical events_with_model_calls={turn_progress.get('events_with_model_calls')}/"
            f"{turn_progress.get('expected_turns')} "
            f"median={format_value(turn_progress.get('median_pct'))}% "
            f"max={format_value(turn_progress.get('max_pct'))}%"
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
        f"LLM attempts business={rolling.get('business_attempts')} "
        f"proxy={rolling.get('proxy_requests')} cache_hit={rolling.get('cache_hit')} "
        f"cache_miss={rolling.get('cache_miss')} bypass={rolling.get('cache_bypass')}"
    )
    print(
        f"LLM failures upstream_429={rolling.get('upstream_429')} "
        f"cooldown_events={rolling.get('rate_limit_failures')} "
        f"quota={rolling.get('quota_rotations')} auth={rolling.get('auth_rotations')} "
        f"parse={rolling.get('parse_failures')} transient={rolling.get('transient_failures')}"
    )
    print(
        f"LLM business errors={rolling.get('business_api_errors')} "
        f"retry_records={rolling.get('business_retry_records')} "
        f"parse_indicators={rolling.get('business_parse_error_indicators')} "
        f"terminal_502_503={rolling.get('terminal_502_503_requests')}"
    )
    print(
        f"LLM now admission={llm_concurrency.get('active')}/{llm_concurrency.get('limit')} "
        f"upstream_inflight={llm_pool.get('inflight')} "
        f"queued={llm_concurrency.get('queued')} keys="
        f"active={llm_pool.get('active')} cooling={llm_pool.get('cooling')} "
        f"quota={llm_pool.get('quota_exceeded')} exhausted={llm_pool.get('exhausted')}"
    )
    llm_policy = llm.get("policy") or {}
    per_key_limits = sorted(set((llm_policy.get("credential_max_inflight") or {}).values()))
    per_key = (
        "/".join(map(str, per_key_limits))
        if per_key_limits
        else llm_policy.get("max_inflight_per_key")
    )
    print(
        f"LLM policy revision={llm_policy.get('revision')} "
        f"global={llm_policy.get('max_upstream_concurrency')} "
        f"per_key={per_key} "
        f"rpm={llm_policy.get('rpm_limit')} "
        f"cooldown_seconds={llm_policy.get('rate_limit_cooldown_seconds')}"
        f" config_revision_matches={llm_policy.get('config_file_revision_matches')}"
    )
    print(
        "LLM cumulative rotations rate_limit={rate_limit} quota={quota} auth={auth} "
        "transient={transient} empty={empty}".format(
            # Gateway metrics expose the short rotation names.
            rate_limit=rotation.get("rate_limit"),
            quota=rotation.get("quota"),
            auth=rotation.get("auth"),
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
    print(f"BGE rolling requests={rolling.get('bge_requests')} 429={rolling.get('bge_429')}")
    capture = data.get("diagnostic_capture") or {}
    print(
        f"diagnostic capture enabled={capture.get('enabled')} "
        f"available={capture.get('exists')} files={capture.get('files')} "
        f"rows={capture.get('rows')} malformed={capture.get('malformed_records')}"
    )
    audit_age = (data.get("llm_audit") or {}).get("last_age_seconds")
    print(f"audit last_age_seconds={format_value(audit_age)}")


def build_remote_command(
    kit: str, window_hours: float, config: str, result: str, *, interpreter: str = ""
) -> str:
    python = Path(interpreter) if interpreter else Path(kit) / ".venv" / "bin" / "python"
    return " ".join(
        [
            shlex.quote(str(python)),
            "-",
            shlex.quote(kit),
            shlex.quote(str(window_hours)),
            shlex.quote(config),
            shlex.quote(result),
        ]
    )


def main() -> int:
    args = parse_args()
    if args.window_hours <= 0:
        raise SystemExit("--window-hours must be positive")
    remote_command = build_remote_command(
        args.kit, args.window_hours, args.config, args.result, interpreter=args.python
    )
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
