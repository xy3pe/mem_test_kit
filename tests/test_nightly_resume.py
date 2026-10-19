import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "linux", "nightly launcher targets Linux")
class NightlyResumeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "kit"
        self.root.mkdir()
        self.base = self.root / "work"
        self.state = self.base / "nightly/state.json"
        self.source = self.root.parent / "engine"
        self.source.mkdir()
        (self.source / "engine.txt").write_text("initial\n")
        self.git(self.source, "init", "-b", "mem2.0")
        self.git(self.source, "add", ".")
        self.git(self.source, "commit", "-m", "initial")
        self.commit = self.git(self.source, "rev-parse", "HEAD").strip()
        shutil.copy(ROOT / "start_nightly.sh", self.root / "start_nightly.sh")
        (self.root / ".gitignore").write_text("config.env\nwork/\n")
        data_dir = self.root / "template/evaluation/benchmark/data"
        data_dir.mkdir(parents=True)
        (data_dir / ".gitkeep").touch()
        tools = self.root / "template/runtime_tools"
        tools.mkdir()
        launch = tools / "launch.sh"
        launch.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "value = lambda key: args[args.index(key) + 1]\n"
            "exp = pathlib.Path(value('--exp'))\n"
            "exp.mkdir(parents=True, exist_ok=True)\n"
            "tools = pathlib.Path(__file__).parent\n"
            "if '--resume' not in args:\n"
            "    (tools / 'run.env').write_text(\"RUN_DATE='\" + value('--run-date') + \"'\\n\")\n"
            "state = exp.parent.parent / 'nightly/state.json'\n"
            "old = json.loads(state.read_text()) if state.exists() else {}\n"
            "payload = dict(status='failed', commit=value('--commit'),\n"
            "    deploy=str(tools.parent), result=str(exp),\n"
            "    num_shards=int(value('--num-shards')),\n"
            "    run_fingerprint=value('--fingerprint'), args=args,\n"
            "    invocations=old.get('invocations', 0) + 1)\n"
            "temp = state.with_suffix('.tmp')\n"
            "temp.write_text(json.dumps(payload)); temp.replace(state)\n"
        )
        launch.chmod(0o755)
        (tools / "dummy.py").touch()
        self.data = self.root.parent / "dataset.json"
        self.data.write_text("[]")
        self.config = {}
        for line in (ROOT / "config.env.example").read_text().splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                if key != "CHAT_MODEL":
                    self.config[key] = value
        self.config["CHAT_MODEL"] = "TestModel"
        self.config.update(
            BASE=str(self.base), REPO_URL=str(self.source), REPO_BRANCH="mem2.0",
            FORMAL_BASE_COMMIT=self.commit, CACHE_ROOT=str(self.base / "cache"),
            FROZEN_S_CLEANED_DATA=str(self.data), PYTHON_BIN=sys.executable,
            EXPECTED_S_CLEANED_SHA256=hashlib.sha256(self.data.read_bytes()).hexdigest(),
        )
        self.write_config()
        (self.root / "start_nightly.sh").chmod(0o755)
        self.git(self.root, "init", "-b", "main")
        self.git(self.root, "add", ".")
        self.git(self.root, "commit", "-m", "initial")

    def git(self, path, *args):
        return subprocess.check_output(
            ["git", "-C", str(path), "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", *args],
            text=True, stderr=subprocess.DEVNULL,
        )

    def write_config(self):
        (self.root / "config.env").write_text(
            "".join(f"{key}={shlex.quote(value)}\n" for key, value in self.config.items())
        )

    def start(self, date="20261014", shards="20", expected=0, skip_preflight="false"):
        old_count = self.read_state().get("invocations", 0) if self.state.exists() else 0
        result = subprocess.run(
            ["bash", str(self.root / "start_nightly.sh"), "--run-date", date,
             "--num-shards", shards, "--skip-preflight", skip_preflight],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        if expected == 0:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.state.exists() and self.read_state().get("invocations", 0) > old_count:
                    return self.read_state()
                time.sleep(0.02)
            self.fail("background launcher did not finish")
        return result

    def read_state(self):
        return json.loads(self.state.read_text())

    def test_same_configuration_resumes_across_days_and_preserves_snapshot(self):
        first = self.start()
        tools = Path(first["deploy"]) / "runtime_tools_nightly_lme500"
        frozen = (tools / "run.env").read_bytes()
        sentinel = Path(first["result"]) / "completed-sample.json"
        sentinel.write_text("keep this result")
        second = self.start(date="20261015")
        self.assertEqual(first["result"], second["result"])
        self.assertIn("--resume", second["args"])
        self.assertEqual(second["args"][second["args"].index("--run-date") + 1], "20261014")
        self.assertEqual(frozen, (tools / "run.env").read_bytes())
        self.assertEqual(sentinel.read_text(), "keep this result")

    def test_model_change_creates_new_run_on_same_day(self):
        first = self.start()
        self.config["CHAT_MODEL"] = "DifferentModel"
        self.write_config()
        second = self.start()
        self.assertNotEqual(first["result"], second["result"])
        self.assertTrue(second["result"].endswith("_r2"))
        self.assertNotIn("--resume", second["args"])

    def test_engine_commit_change_creates_new_run(self):
        first = self.start()
        (self.source / "engine.txt").write_text("changed\n")
        self.git(self.source, "commit", "-am", "change")
        self.config["FORMAL_BASE_COMMIT"] = self.git(self.source, "rev-parse", "HEAD").strip()
        self.write_config()
        second = self.start()
        self.assertNotEqual(first["deploy"], second["deploy"])
        self.assertNotIn("--resume", second["args"])

    def test_answer_judge_effort_change_creates_new_run(self):
        self.config["ANSWER_JUDGE_REASONING_EFFORT"] = "low"
        self.write_config()
        first = self.start()
        self.config["ANSWER_JUDGE_REASONING_EFFORT"] = "high"
        self.write_config()
        second = self.start()
        self.assertNotEqual(first["run_fingerprint"], second["run_fingerprint"])
        self.assertNotEqual(first["result"], second["result"])
        self.assertNotIn("--resume", second["args"])

    def test_uncommitted_operational_code_change_does_not_create_new_run(self):
        first = self.start()
        (self.root / "template/runtime_tools/dummy.py").write_text("changed = True\n")
        second = self.start()
        self.assertEqual(first["run_fingerprint"], second["run_fingerprint"])
        self.assertEqual(first["deploy"], second["deploy"])
        self.assertIn("--resume", second["args"])

    def test_token_limit_switch_change_creates_new_run(self):
        first = self.start()
        self.config["CHAT_TOKEN_LIMIT_ENABLED"] = "true"
        self.write_config()
        second = self.start()
        self.assertNotEqual(first["run_fingerprint"], second["run_fingerprint"])
        self.assertNotEqual(first["result"], second["result"])
        self.assertNotIn("--resume", second["args"])

    def test_skip_preflight_change_does_not_create_new_run(self):
        first = self.start(skip_preflight="false")
        second = self.start(skip_preflight="true")
        self.assertEqual(
            second["args"][second["args"].index("--skip-preflight") + 1], "true"
        )
        self.assertEqual(first["run_fingerprint"], second["run_fingerprint"])
        self.assertIn("--resume", second["args"])
        self.assertEqual(
            second["args"][second["args"].index("--skip-preflight") + 1], "true"
        )

    def test_shard_count_change_does_not_create_new_run(self):
        first = self.start()
        second = self.start(shards="4")
        self.assertEqual(first["result"], second["result"])
        self.assertEqual(second["num_shards"], 4)

    def test_running_state_refuses_start(self):
        state = self.start()
        state["status"] = "running"
        self.state.write_text(json.dumps(state))
        result = self.start(expected=4)
        self.assertIn("still running", result.stderr)

    def test_complete_same_day_result_is_not_overwritten(self):
        state = self.start()
        state["status"] = "complete"
        self.state.write_text(json.dumps(state))
        self.start(expected=5)
        self.assertEqual(state, self.read_state())

    def test_no_fingerprint_creates_new_run_without_guessing(self):
        state = self.start()
        state.pop("run_fingerprint")
        self.state.write_text(json.dumps(state))
        second = self.start()
        self.assertNotIn("--resume", second["args"])
        self.assertTrue(second["result"].endswith("_r2"))

    def test_corrupt_dataset_cannot_resume(self):
        first = self.start()
        self.data.write_text("corrupt")
        self.start(expected=6)
        self.assertEqual(first, self.read_state())

    def test_actual_launch_rejects_mismatched_fingerprint(self):
        state = self.start()
        tools = Path(state["deploy"]) / "runtime_tools_nightly_lme500"
        shutil.copy(ROOT / "template/runtime_tools/launch.sh", tools / "launch.sh")
        exp = Path(state["result"])
        (exp / "runtime").mkdir()
        (exp / "runtime/manifest.txt").write_text("run_fingerprint=wrong\n")
        result = subprocess.run(
            ["bash", str(tools / "launch.sh"), "--resume", "--exp", str(exp),
             "--commit", self.commit, "--run-date", "20261014",
             "--fingerprint", state["run_fingerprint"]],
            env={**os.environ, "MEM2_LME_CONFIG": str(self.root / "config.env")},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("fingerprint mismatch", result.stderr)

    def test_resume_launcher_keeps_frozen_files_and_removes_stale_markers(self):
        state = self.start()
        tools = Path(state["deploy"]) / "runtime_tools_nightly_lme500"
        shutil.copy(ROOT / "template/runtime_tools/launch.sh", tools / "launch.sh")
        shutil.copy(ROOT / "template/runtime_tools/update_state.py", tools / "update_state.py")
        exp = Path(state["result"])
        runtime = exp / "runtime"
        runtime.mkdir()
        manifest = runtime / "manifest.txt"
        manifest.write_text(f"run_fingerprint={state['run_fingerprint']}\n")
        (runtime / "code_hashes.txt").write_text("frozen hashes\n")
        (exp / "EXPERIMENT_FAILED").touch()
        for shard in range(2):
            directory = exp / f"shards/shard{shard}"
            directory.mkdir(parents=True)
            (directory / "SHARD_DONE").touch()
        complete = exp / "shards/shard0/samples/s000/COMPLETE"
        complete.parent.mkdir(parents=True)
        complete.touch()
        stubs = self.root.parent / "stubs"
        stubs.mkdir()
        for name in ("curl", "ss", "redis-server", "sleep"):
            path = stubs / name
            path.write_text("#!/bin/sh\nexit 0\n")
            path.chmod(0o755)
        python = stubs / "python"
        python.write_text(
            f"#!{sys.executable}\n"
            "import runpy, sys\n"
            "if sys.argv[1].endswith('update_state.py'):\n"
            "    script = sys.argv[1]; sys.argv = sys.argv[1:]; runpy.run_path(script, run_name='__main__')\n"
        )
        python.chmod(0o755)
        for name in ("chat-key", "embed-key"):
            key = self.root.parent / name
            key.write_text("test-only")
            key.chmod(0o600)
        self.config.update(
            CHAT_KEY_FILE=str(self.root.parent / "chat-key"),
            EMBED_KEY_FILE=str(self.root.parent / "embed-key"),
            PYTHON_BIN=str(python), REDIS_BIN=str(stubs / "redis-server"),
        )
        self.write_config()
        for name in ("run_shard.sh", "finalize.sh"):
            (tools / name).write_text(
                "#!/bin/sh\n"
                f"touch '{runtime / (name + '.called')}'\n"
                f"if [ -n \"${{NIGHTLY_SAMPLE_FILTER:-}}\" ]; then touch '{runtime / 'preflight.called'}'; fi\n"
            )
            (tools / name).chmod(0o755)
        variables = dict(self.config)
        variables.update(
            REPO=state["deploy"], EXP=str(exp), TOOLS=str(tools), PY=str(python),
            RUN_DATE="20261014", COMMIT=self.commit, COMMIT_SHORT=self.commit[:8],
            NUM_SHARDS="2", STATE=str(self.state), RUN_FINGERPRINT=state["run_fingerprint"],
            SKIP_PREFLIGHT="true",
        )
        (tools / "run.env").write_text(
            "".join(f"{key}={shlex.quote(value)}\n" for key, value in variables.items())
        )
        frozen = [(p, p.read_bytes()) for p in (
            tools / "run.env", manifest, runtime / "code_hashes.txt",
        )]
        result = subprocess.run(
            ["bash", str(tools / "launch.sh"), "--resume", "--exp", str(exp),
             "--commit", self.commit, "--run-date", "20261014", "--num-shards", "2",
             "--skip-preflight", "true",
             "--fingerprint", state["run_fingerprint"]],
            env={**os.environ, "MEM2_LME_CONFIG": str(self.root / "config.env"),
                 "RUN_FINGERPRINT": state["run_fingerprint"],
                 "PATH": str(stubs) + os.pathsep + os.environ["PATH"]},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        deadline = time.monotonic() + 5
        while not (runtime / "finalize.sh.called").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((runtime / "finalize.sh.called").exists())
        self.assertFalse((runtime / "preflight.called").exists())
        self.assertFalse((exp / "EXPERIMENT_FAILED").exists())
        self.assertFalse(list(exp.glob("shards/shard*/SHARD_DONE")))
        self.assertTrue(complete.exists())
        for path, content in frozen:
            self.assertEqual(path.read_bytes(), content)

    def test_worker_skips_complete_sample_and_appends_attempt(self):
        state = self.start()
        tools = Path(state["deploy"]) / "runtime_tools_nightly_lme500"
        shutil.copy(ROOT / "template/runtime_tools/run_shard.sh", tools / "run_shard.sh")
        (tools / "samples_full.txt").write_text("0\n1\n")
        exp = Path(state["result"])
        completed = exp / "shards/shard0/samples/s000"
        completed.mkdir(parents=True)
        (completed / "COMPLETE").touch()
        (completed / "result.json").write_text("preserve canonical")
        failed = exp / "shards/shard0/samples/s001"
        (failed / "attempt4").mkdir(parents=True)
        (failed / "attempt4/run.log").write_text("preserve old attempt")
        stubs = self.root.parent / "stubs"
        stubs.mkdir()
        for name in ("curl", "sleep"):
            path = stubs / name
            path.write_text("#!/bin/sh\nexit 0\n")
            path.chmod(0o755)
        python = stubs / "python"
        python.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "if args[0] == '-':\n"
            "    raise SystemExit(subprocess.call([sys.executable, *args]))\n"
            "if args[0].endswith('run_e2e_eval.py'):\n"
            "    pathlib.Path(args[args.index('--json') + 1]).write_text('{}')\n"
        )
        python.chmod(0o755)
        variables = dict(self.config)
        variables.update(
            REPO=state["deploy"], EXP=str(exp), TOOLS=str(tools), PY=str(python),
            RUN_DATE="20261014", COMMIT_SHORT=self.commit[:8], SAMPLE_ATTEMPTS="1",
        )
        (tools / "run.env").write_text(
            "".join(f"{key}={shlex.quote(value)}\n" for key, value in variables.items())
        )
        result = subprocess.run(
            ["bash", str(tools / "run_shard.sh"), "0", "1"],
            env={**os.environ, "PATH": str(stubs) + os.pathsep + os.environ["PATH"]},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((completed / "result.json").read_text(), "preserve canonical")
        self.assertFalse((completed / "attempt1").exists())
        self.assertEqual((failed / "attempt4/run.log").read_text(), "preserve old attempt")
        self.assertTrue((failed / "attempt5/result.json").exists())
        self.assertEqual((failed / "canonical_attempt.txt").read_text().strip(), "5")
        self.assertTrue((failed / "COMPLETE").exists())


if __name__ == "__main__":
    unittest.main()
