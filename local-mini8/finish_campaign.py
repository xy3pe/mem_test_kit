"""Monitor one primary run, recover rate-limited histories once, and consolidate both attempts."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time

from daily_metrics import read, save, write_report


def snapshot(primary, recovery, phase, histories=()):
    view = {"phase": phase, "primary": primary.name, "recovery": recovery.name,
            "recovery_histories": list(histories), "updated_at_unix": time.time()}
    save(primary/"campaign-phase.json", json.dumps(view, indent=2)+"\n")


def monitor_primary(primary):
    while not (primary/"runtime/canonical-launcher.json").exists():
        write_report(primary)
        time.sleep(60)
    write_report(primary)
    stats = read(primary/"daily-metrics.json")
    limited = set()
    for row in stats["errors"]:
        if "rate limit" in row[-1].lower() or "429" in row[-1]:
            limited.add(row[2])
    return sorted(j["history"] for j in stats["jobs"] if j["kind"]=="history_build"
                  and j["status"]=="failed" and j["history"] in limited)


def finish(primary, recovery):
    snapshot(primary, recovery, "primary_running")
    histories = monitor_primary(primary)
    if histories:
        snapshot(primary, recovery, "recovering_rate_limited_histories", histories)
        env = {**os.environ, "MINI8_RECOVERY_HISTORIES": ",".join(histories)}
        terminal = recovery/"runtime/canonical-launcher.json"
        if not terminal.exists():
            cmd = [str(Path(__file__).with_name("daily.sh")), str(recovery)]
            with subprocess.Popen(cmd, env=env) as process:
                while process.poll() is None:
                    try:
                        process.wait(timeout=60)
                    except subprocess.TimeoutExpired:
                        if (recovery/"cache-deployment.json").exists():
                            write_report(recovery)
                            write_report(primary, include=[recovery])
                if process.returncode != 0 and not terminal.exists():
                    snapshot(primary,recovery,"recovery_interrupted",histories)
                    raise RuntimeError(f"Recovery runner exited {process.returncode} before terminal state")
        write_report(primary, include=[recovery])
    snapshot(primary,recovery,"finished",histories)
    print(primary/("campaign-report.html" if histories else "daily-report.html"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("primary", type=Path)
    parser.add_argument("recovery", type=Path)
    args = parser.parse_args()
    finish(args.primary.resolve(), args.recovery.resolve())
