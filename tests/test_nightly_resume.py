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


DUMMY_LAUNCH = """#!/usr/bin/env python3
import json
import os
import pathlib
import shlex
import shutil
import sys

args = sys.argv[1:]
value = lambda key: args[args.index(key) + 1]
optional = lambda key: args[args.index(key) + 1] if key in args else ""
exp = pathlib.Path(value("--exp"))
exp.mkdir(parents=True, exist_ok=True)
tools = pathlib.Path(__file__).parent
deploy = tools.parent
identity = json.loads(pathlib.Path(value("--identity-file")).read_text())
state_path = pathlib.Path(os.environ["BASE"]) / "nightly/state.json"
old = json.loads(state_path.read_text()) if state_path.exists() else {}
runtime = exp / "runtime"
runtime.mkdir(exist_ok=True)
shutil.copyfile(value("--identity-file"), runtime / "identity.json")
(runtime / "manifest.txt").write_text("identity\\n")
if "--resume" not in args:
    variables = {
        "BASE": os.environ["BASE"],
        "REPO": str(deploy),
        "EXP": str(exp),
        "TOOLS": str(tools),
        "PY": os.environ["PYTHON_BIN"],
        "RUN_DATE": value("--run-date"),
        "COMMIT_SHORT": value("--commit")[:8],
        "COMMIT": value("--commit"),
        "RUN_ID": value("--run-id"),
        "ATTEMPT_ID": value("--attempt-id"),
        "RUN_LABEL": os.environ["RUN_LABEL"],
        "ATTEMPT_KIND": os.environ["ATTEMPT_KIND"],
        "IDENTITY_FILE": str(runtime / "identity.json"),
        "KIT_COMMIT": identity["release_identity"]["commit_sha"],
        "SUT_COMMIT": identity["release_identity"]["sut_commit_sha"],
        "RELEASE_CONTRACT_SHA256": identity["release_identity"]["release_contract_sha256"],
        "METHOD_FINGERPRINT": identity["method_fingerprint"],
        "RUNTIME_DEPLOYMENT_ID": identity["runtime_deployment_id"],
        "LLM_POLICY_REVISION": identity["runtime_policy_revisions"]["llm"],
        "EMBEDDING_POLICY_REVISION": identity["runtime_policy_revisions"]["embedding"],
        "REDIS_PORT": os.environ["REDIS_PORT"],
        "BGE_PORT": os.environ["BGE_PORT"],
        "EXTRACT_CHAT_PORT": os.environ["EXTRACT_CHAT_PORT"],
        "QA_CHAT_PORT": os.environ["QA_CHAT_PORT"],
        "CHAT_MODEL": os.environ["CHAT_MODEL"],
        "ANSWER_JUDGE_MODEL": os.environ["ANSWER_JUDGE_MODEL"],
        "EXTRACT_REASONING_EFFORT": os.environ["EXTRACT_REASONING_EFFORT"],
        "ANSWER_JUDGE_REASONING_EFFORT": os.environ["ANSWER_JUDGE_REASONING_EFFORT"],
        "ANSWER_JUDGE_THINKING_ENABLED": os.environ["ANSWER_JUDGE_THINKING_ENABLED"],
        "CHAT_TOKEN_LIMIT_ENABLED": os.environ["CHAT_TOKEN_LIMIT_ENABLED"],
        "QUERY_REWRITE_ENABLED": os.environ.get("QUERY_REWRITE_ENABLED", "false"),
        "SKIP_PREFLIGHT": value("--skip-preflight"),
        "SAMPLES_FILE": value("--samples-file"),
        "MEMORY_STORE_REUSE_RESULT": optional("--memory-store-reuse-result"),
        "MEMORY_STORE_REUSE_RUN_ID": optional("--memory-store-reuse-run-id"),
        "EMBED_MODEL": os.environ["EMBED_MODEL"],
        "MILVUS_LOW": os.environ["MILVUS_LOW"],
        "MILVUS_HIGH": os.environ["MILVUS_HIGH"],
        "MILVUS_EXPECTED_VERSION": os.environ["MILVUS_EXPECTED_VERSION"],
        "ES_URL": os.environ["ES_URL"],
        "STATE": str(state_path),
        "WORKERS": value("--workers"),
        "ANSWER_MAX_TOKENS": os.environ["ANSWER_MAX_TOKENS"],
        "JUDGE_MAX_TOKENS": os.environ["JUDGE_MAX_TOKENS"],
    }
    (tools / "run.env").write_text(
        "".join(f"{key}={shlex.quote(value)}\\n" for key, value in variables.items())
    )
payload = {
    "status": "failed",
    "commit": value("--commit"),
    "deploy": str(deploy),
    "result": str(exp),
    "scheduler_max_workers": int(value("--workers")),
    "run_id": value("--run-id"),
    "attempt_id": int(value("--attempt-id")),
    "attempt_kind": os.environ["ATTEMPT_KIND"],
    "run_date": value("--run-date"),
    "run_label": os.environ["RUN_LABEL"],
    "kit_commit": identity["release_identity"]["commit_sha"],
    "sut_commit": identity["release_identity"]["sut_commit_sha"],
    "release_contract_sha256": identity["release_identity"]["release_contract_sha256"],
    "method_fingerprint": identity["method_fingerprint"],
    "runtime_deployment_id": identity["runtime_deployment_id"],
    "llm_policy_revision": identity["runtime_policy_revisions"]["llm"],
    "embedding_policy_revision": identity["runtime_policy_revisions"]["embedding"],
    "identity_file": str(runtime / "identity.json"),
    "skip_preflight": value("--skip-preflight"),
    "samples_file": value("--samples-file"),
    "memory_store_reuse_result": optional("--memory-store-reuse-result"),
    "memory_store_reuse_run_id": optional("--memory-store-reuse-run-id"),
    "args": args,
    "invocations": old.get("invocations", 0) + 1,
}
temp = state_path.with_suffix(".tmp")
temp.write_text(json.dumps(payload))
temp.replace(state_path)
"""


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
        method_sources = (
            ROOT / "template/evaluation/configs/method_sources.txt"
        ).read_text()
        for relative in method_sources.splitlines():
            if relative.startswith("jiuwen_memory/"):
                path = self.source / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"# {relative}\n")
        self.git(self.source, "init", "-b", "mem2.0")
        self.git(self.source, "add", ".")
        self.git(self.source, "commit", "-m", "initial")
        self.commit = self.git(self.source, "rev-parse", "HEAD").strip()

        shutil.copy(ROOT / "start_nightly.sh", self.root / "start_nightly.sh")
        shutil.copytree(
            ROOT / "template/evaluation",
            self.root / "template/evaluation",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copytree(
            ROOT / "template/runtime_tools",
            self.root / "template/runtime_tools",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        dummy = self.root / "template/runtime_tools/launch.sh"
        dummy.write_text(DUMMY_LAUNCH)
        dummy.chmod(0o755)
        (self.root / ".gitignore").write_text(
            "config.env\nwork/\n__pycache__/\n*.pyc\n"
        )

        self.data = self.root.parent / "dataset.json"
        self.data.write_text("[]")
        self.samples = self.root.parent / "samples.txt"
        self.samples.write_text("0\n1\n")
        self.chat_key = self.root.parent / "chat-key"
        self.embed_key = self.root.parent / "embed-key"
        self.chat_key.write_text("test-chat-key")
        self.embed_key.write_text("test-embed-key")
        self.chat_key.chmod(0o600)
        self.embed_key.chmod(0o600)

        self.config = {}
        for line in (ROOT / "config.env.example").read_text().splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                self.config[key] = value
        self.config.update(
            BASE=str(self.base),
            REPO_URL=str(self.source),
            REPO_BRANCH="mem2.0",
            FORMAL_BASE_COMMIT=self.commit,
            CACHE_ROOT=str(self.base / "cache"),
            FROZEN_S_CLEANED_DATA=str(self.data),
            PYTHON_BIN=sys.executable,
            EXPECTED_S_CLEANED_SHA256=hashlib.sha256(self.data.read_bytes()).hexdigest(),
            CHAT_KEY_FILE=str(self.chat_key),
            EMBED_KEY_FILE=str(self.embed_key),
            CHAT_MODEL="TestModel",
            SAMPLES_FILE=str(self.samples),
            SCHEDULER_MAX_WORKERS="4",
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
            text=True,
            stderr=subprocess.DEVNULL,
        )

    def write_config(self):
        (self.root / "config.env").write_text(
            "".join(f"{key}={shlex.quote(value)}\n" for key, value in self.config.items())
        )

    def start(self, date="20261014", workers="4", expected=0, skip_preflight="false"):
        old_count = self.read_state().get("invocations", 0) if self.state.exists() else 0
        result = subprocess.run(
            ["bash", str(self.root / "start_nightly.sh"), "--run-date", date,
             "--workers", workers, "--skip-preflight", skip_preflight],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        if expected == 0:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if self.state.exists() and self.read_state().get("invocations", 0) > old_count:
                    return self.read_state()
                time.sleep(0.02)
            self.fail("background launcher did not finish")
        return result

    def read_state(self):
        return json.loads(self.state.read_text())

    def test_same_configuration_resumes_and_preserves_frozen_files(self):
        first = self.start()
        tools = Path(first["deploy"]) / "runtime_tools_nightly_lme500"
        frozen = (tools / "run.env").read_bytes()
        identity = (Path(first["result"]) / "runtime/identity.json").read_bytes()
        sentinel = Path(first["result"]) / "completed-sample.json"
        sentinel.write_text("keep this result")

        second = self.start(date="20261015", workers="8", skip_preflight="true")

        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["deploy"], second["deploy"])
        self.assertEqual(first["result"], second["result"])
        self.assertEqual(second["scheduler_max_workers"], 8)
        self.assertEqual(second["skip_preflight"], "true")
        self.assertIn("--resume", second["args"])
        self.assertEqual(frozen, (tools / "run.env").read_bytes())
        self.assertEqual(identity, (Path(first["result"]) / "runtime/identity.json").read_bytes())
        self.assertEqual(sentinel.read_text(), "keep this result")

    def test_worker_limit_accepts_40_and_rejects_41(self):
        state = self.start(workers="40")
        self.assertEqual(state["scheduler_max_workers"], 40)
        self.start(date="20261015", workers="41", expected=2)

    def test_sample_selection_changes_create_new_run(self):
        first = self.start()
        self.samples.write_text("1\n2\n")
        second = self.start()
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertNotIn("--resume", second["args"])
        self.assertEqual(second["attempt_kind"], "new_run")

    def test_method_changes_create_new_runs(self):
        first = self.start()
        runs = [first]
        for key, value in (
            ("ANSWER_JUDGE_REASONING_EFFORT", ""),
            ("CHAT_MODEL", "DifferentModel"),
            ("ANSWER_JUDGE_MODEL", "DifferentQaModel"),
            ("ANSWER_JUDGE_THINKING_ENABLED", "false"),
            ("CHAT_TOKEN_LIMIT_ENABLED", "true"),
        ):
            self.config[key] = value
            self.write_config()
            runs.append(self.start())
        self.assertEqual(
            [run["run_id"] for run in runs],
            [f"20261014_nightly_r{index}" for index in range(1, 7)],
        )
        self.assertEqual(len({run["result"] for run in runs}), len(runs))
        for run in runs[1:]:
            self.assertNotIn("--resume", run["args"])
            self.assertEqual(run["attempt_kind"], "new_run")

    def test_deployment_change_creates_new_attempt_for_same_run(self):
        first = self.start()
        self.config["QA_CHAT_PORT"] = "18940"
        self.write_config()
        second = self.start()
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(second["attempt_id"], 2)
        self.assertEqual(second["attempt_kind"], "new_attempt")
        self.assertNotEqual(first["deploy"], second["deploy"])
        self.assertNotEqual(first["result"], second["result"])
        self.assertNotIn("--resume", second["args"])

    def test_runtime_policy_and_key_changes_resume(self):
        first = self.start()
        self.config.update(
            CHAT_CONCURRENCY="8",
            BGE_CONCURRENCY="64",
        )
        self.chat_key.write_text("rotated-chat-key")
        self.write_config()
        second = self.start(skip_preflight="true")
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["runtime_deployment_id"], second["runtime_deployment_id"])
        self.assertEqual(first["llm_policy_revision"], second["llm_policy_revision"])
        self.assertIn("--resume", second["args"])

    def test_old_state_without_identity_creates_new_run(self):
        self.start()
        state = self.read_state()
        for key in (
            "method_fingerprint",
            "runtime_deployment_id",
            "kit_commit",
            "release_contract_sha256",
            "llm_policy_revision",
            "embedding_policy_revision",
        ):
            state.pop(key)
        self.state.write_text(json.dumps(state))
        second = self.start()
        self.assertEqual(second["run_id"], "20261014_nightly_r2")
        self.assertNotIn("--resume", second["args"])

    def test_running_and_complete_states_refuse_start(self):
        state = self.start()
        state["status"] = "running"
        self.state.write_text(json.dumps(state))
        running = self.start(expected=4)
        self.assertIn("still running", running.stderr)

        state["status"] = "complete"
        self.state.write_text(json.dumps(state))
        complete = self.start(expected=5)
        self.assertIn("already complete", complete.stderr)

    def test_dirty_kit_refuses_formal_start(self):
        (self.root / "untracked.txt").write_text("dirty")
        result = self.start(expected=7)
        self.assertIn("clean kit Git worktree", result.stderr)

    def test_actual_launch_rejects_missing_or_changed_sealed_overlay(self):
        state = self.start()
        tools = Path(state["deploy"]) / "runtime_tools_nightly_lme500"
        env = {**os.environ, "MEM2_LME_CONFIG": str(self.root / "config.env")}
        shutil.copy(ROOT / "template/runtime_tools/launch.sh", tools / "launch.sh")
        missing = subprocess.run(
            ["bash", str(tools / "launch.sh"), "--resume", "--exp", state["result"],
             "--commit", self.commit, "--run-date", state["run_date"],
             "--identity-file", str(Path(state["result"]) / "missing.json"),
             "--run-id", state["run_id"], "--attempt-id", str(state["attempt_id"])],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(missing.returncode, 3, missing.stderr)

        changed = subprocess.run(
            ["bash", str(tools / "launch.sh"), "--resume", "--exp", state["result"],
             "--commit", self.commit, "--run-date", state["run_date"],
             "--identity-file", str(Path(state["result"]) / "runtime/identity.json"),
             "--run-id", state["run_id"], "--attempt-id", str(state["attempt_id"])],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(changed.returncode, 3, changed.stderr)
        self.assertIn("deployment overlay files changed", changed.stderr)



if __name__ == "__main__":
    unittest.main()
