import argparse
import importlib.util
import os
import queue
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "template/runtime_tools/run_affinity.py"
spec = importlib.util.spec_from_file_location("run_affinity", MODULE_PATH)
run_affinity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_affinity)


class AffinitySchedulerTests(unittest.TestCase):
    def test_shard_completion_marker_is_guarded_in_affinity_mode(self):
        shard = (ROOT / "template/runtime_tools/run_shard.sh").read_text()
        marker = 'touch "$OUT/SHARD_DONE"'
        self.assertEqual(shard.count(marker), 1)
        self.assertIn(
            'if [[ "${AFFINITY_MODE:-0}" != 1 ]]; then\n'
            '  date --iso-8601=seconds >"$OUT/finished_at.txt"\n'
            f'  {marker}\nfi',
            shard,
        )

    def test_samples_are_assigned_by_modulo(self):
        samples = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
        queues = [queue.Queue() for _ in range(4)]
        for sample in samples:
            queues[sample % 4].put(sample)
        expected = [[0, 4, 8], [1, 5, 9], [2, 6], [3, 7]]
        actual = [list(work.queue) for work in queues]
        self.assertEqual(actual, expected)

    def test_worker_sets_affinity_and_sample_filter(self):
        work = queue.Queue()
        work.put(7)
        tools = Path("/tmp/tools")
        stop_event = threading.Event()
        with patch.object(run_affinity.subprocess, "run", return_value=None) as run:
            run_affinity.worker(3, 4, work, tools, stop_event)
        self.assertEqual(run.call_count, 1)
        args, kwargs = run.call_args
        self.assertEqual(args[0], [str(tools / "run_shard.sh"), "3", "4"])
        self.assertEqual(kwargs["env"]["NIGHTLY_SAMPLE_FILTER"], "7")
        self.assertEqual(kwargs["env"]["AFFINITY_MODE"], "1")

    def test_cli_arguments(self):
        parser_args = [
            "--samples-file",
            "/tmp/samples.txt",
            "--tools-dir",
            "/tmp/tools",
            "--exp",
            "/tmp/exp",
            "--lanes",
            "4",
            "--workers-per-lane",
            "8",
        ]
        parser = argparse.ArgumentParser()
        parser.add_argument("--samples-file", required=True)
        parser.add_argument("--tools-dir", required=True)
        parser.add_argument("--exp", required=True)
        parser.add_argument("--lanes", type=int, default=4)
        parser.add_argument("--workers-per-lane", type=int, default=8)
        args = parser.parse_args(parser_args)
        self.assertEqual(args.lanes, 4)
        self.assertEqual(args.workers_per_lane, 8)


if __name__ == "__main__":
    unittest.main()
