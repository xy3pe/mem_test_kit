"""Remote health probe helper functions embedded over SSH."""

from __future__ import annotations

REMOTE_HELPERS = r"""
import json
import os
import re
import sqlite3
import statistics
import site
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}


def manifest_local_token(path, provider_name):
    if not path:
        return None
    manifest = read_json(path)
    if not isinstance(manifest, dict) or "_error" in manifest:
        return None
    providers = manifest.get("providers")
    if not isinstance(providers, dict):
        return None
    provider = providers.get(provider_name)
    if not isinstance(provider, dict):
        return None
    tokens = provider.get("local_tokens")
    if not isinstance(tokens, list) or not tokens:
        return None
    token = str(tokens[0]).strip()
    return token or None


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


def state_path_for_config(kit, config_path):
    if not config_path:
        return kit / "work" / "nightly" / "state.json", None
    config = parse_env(Path(config_path))
    base = config.get("BASE")
    if not base:
        return None, f"config BASE is missing: {config_path}"
    return Path(base) / "nightly" / "state.json", None


def resolve_run_source(kit, config_path, result_path):
    if result_path:
        result = Path(result_path)
        run_id = result.name
        store = result / "runtime" / "run_store.sqlite3"
        if store.is_file():
            try:
                conn = sqlite3.connect(f"{store.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
                try:
                    rows = conn.execute("SELECT run_id FROM runs LIMIT 2").fetchall()
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                return None, None, f"Cannot read RunStore: {exc}"
            if len(rows) != 1 or not rows[0][0]:
                return None, None, "Cannot identify unique run_id in RunStore"
            run_id = rows[0][0]
        return {
            "run_id": run_id,
            "status": "unknown",
            "commit": "",
            "result": result_path,
            "deploy": "",
        }, None, None
    state_path, error = state_path_for_config(kit, config_path)
    if error:
        return None, state_path, error
    return read_json(state_path), state_path, None


def read_process_env(pid_file):
    try:
        pid = Path(pid_file).read_text(encoding="utf-8").strip()
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    values = {}
    for item in raw.split(b"\0"):
        if not item or b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        values[key.decode("utf-8", errors="replace")] = value.decode(
            "utf-8", errors="replace"
        )
    return values


def audit_module_root(kit, run_env):
    for entry in run_env.get("PYTHONPATH", "").split(":"):
        root = Path(entry)
        if root.is_absolute() and (
            root / "mem_eval" / "engine" / "audit_observability.py"
        ).is_file():
            return root
    return kit


def url_port(value):
    match = re.match(r"^https?://[^/:]+:(\d+)(?:/|$)", str(value or ""))
    return int(match.group(1)) if match else None


def gateway_runtime_files(port, module_name):
    try:
        output = subprocess.run(
            ["ps", "-eo", "args="],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:
        return None, None
    needle = f"--port {port}"
    for line in output.splitlines():
        if module_name not in line or needle not in line:
            continue
        parts = line.split()
        values = {}
        for index, part in enumerate(parts[:-1]):
            if part in ("--config", "--manifest"):
                values[part] = Path(parts[index + 1])
        return values.get("--manifest"), values.get("--config")
    return None, None


def fetch_metrics(port, token, timeout=3.0):
    if not token:
        return None, "gateway config has no local token"
    try:
        request = Request(
            f"http://127.0.0.1:{port}/metrics",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urlopen(request, timeout=timeout) as response:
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


def canonical_events_with_model_calls(audit_path, expected_ids):
    seen = set()
    try:
        with audit_path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict) and row.get("event") == "model_call_attempt":
                    key = row.get("seed_key")
                    if isinstance(key, str) and key in expected_ids:
                        seen.add(key)
    except OSError:
        return None
    return len(seen)


def canonical_history_progress(worker_args):
    if not re.search(r"(?:^|\s)\S*canonical_job_worker\.py\s+history_build(?:\s|$)", worker_args):
        return None
    history_match = re.search(r"--history-artifact\s+(\S+)", worker_args)
    output_match = re.search(r"--output-dir\s+(\S+)", worker_args)
    if not history_match or not output_match:
        return None
    history_payload = read_json(history_match.group(1))
    try:
        event_ids = {event["event_id"] for event in history_payload["history"]["events"]}
    except (KeyError, TypeError):
        return None
    audit = Path(output_match.group(1)) / "api_audit.jsonl"
    observed = canonical_events_with_model_calls(audit, event_ids)
    return (observed, len(event_ids)) if observed is not None else None


def canonical_turn_progress(items):
    values = [
        (max(0, int(done)), int(total))
        for done, total in items
        if int(total) > 0
    ]
    if not values:
        return {
            "workers": 0,
            "events_with_model_calls": 0,
            "expected_turns": 0,
            "min_pct": None,
            "median_pct": None,
            "max_pct": None,
        }
    percentages = [100.0 * done / total for done, total in values]
    return {
        "workers": len(values),
        "events_with_model_calls": sum(done for done, _ in values),
        "expected_turns": sum(total for _, total in values),
        "min_pct": round(min(percentages), 1),
        "median_pct": round(statistics.median(percentages), 1),
        "max_pct": round(max(percentages), 1),
    }




def canonical_completion_ready(result, run_id, status, jobs):
    if status != "completed" or not jobs["terminal"]:
        return False
    if any(jobs[key] for key in ("failed", "blocked", "cancelled")):
        return False
    launcher = read_json(result / "runtime" / "canonical-launcher.json")
    return (
        isinstance(launcher, dict)
        and launcher.get("run_id") == run_id
        and launcher.get("status") == "completed"
        and (result / "report.json").is_file()
        and (result / "report.md").is_file()
    )

"""
