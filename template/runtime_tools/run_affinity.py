#!/usr/bin/env python3
"""Lane-affinity scheduler for the nightly LongMemEval run."""

from __future__ import annotations

import argparse
import os
import queue
import subprocess
import threading
from pathlib import Path


def read_samples(path: Path) -> list[int]:
    samples = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            samples.append(int(line))
    return samples


def worker(
    lane: int,
    lanes: int,
    work: "queue.Queue[int]",
    tools: Path,
    stop_event: threading.Event,
) -> None:
    while not stop_event.is_set():
        try:
            sample = work.get_nowait()
        except queue.Empty:
            return
        env = os.environ.copy()
        env["NIGHTLY_SAMPLE_FILTER"] = str(sample)
        env["AFFINITY_MODE"] = "1"
        try:
            subprocess.run(
                [str(tools / "run_shard.sh"), str(lane), str(lanes)],
                env=env,
                check=False,
            )
        finally:
            work.task_done()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples-file", required=True)
    parser.add_argument("--tools-dir", required=True)
    parser.add_argument("--exp", required=True)
    parser.add_argument("--lanes", type=int, default=4)
    parser.add_argument("--workers-per-lane", type=int, default=8)
    args = parser.parse_args()

    samples = read_samples(Path(args.samples_file))
    tools = Path(args.tools_dir)
    stop_event = threading.Event()
    queues = [queue.Queue() for _ in range(args.lanes)]
    for sample in samples:
        queues[sample % args.lanes].put(sample)

    threads = []
    for lane, work in enumerate(queues):
        for _ in range(args.workers_per_lane):
            thread = threading.Thread(
                target=worker,
                args=(lane, args.lanes, work, tools, stop_event),
                name=f"affinity-lane{lane}",
                daemon=True,
            )
            thread.start()
            threads.append(thread)
    for thread in threads:
        thread.join()
    exp = Path(args.exp)
    for lane in range(args.lanes):
        shard_dir = exp / "shards" / f"shard{lane}"
        shard_dir.mkdir(parents=True, exist_ok=True)
        (shard_dir / "finished_at.txt").write_text(
            __import__("datetime").datetime.now().isoformat() + "\n"
        )
        (shard_dir / "SHARD_DONE").touch()


if __name__ == "__main__":
    main()
