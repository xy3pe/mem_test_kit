"""Integration tests for Phase 1 (#/daily trigger/monitor/stop) & Phase 2 (#/config fork/MR, shared_ro, task-vs-daily diff)."""

from __future__ import annotations

import fcntl
import http.client
import json
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "local-mini8"), str(ROOT / "template")]

import console
from evaluation.control import daily_console as tasks
from evaluation.control import daily_trigger
from evaluation.control import sut_source
from suite_config import load_suite_config


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=t@example.com", *args],
        text=True,
    ).strip()


def _make_sut_repo(path: Path, marker: str = "official") -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "mem2.0", str(path)], check=True)
    (path / "jiuwen_memory" / "api").mkdir(parents=True, exist_ok=True)
    (path / "jiuwen_memory" / "api" / "__init__.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", f"init {marker}")
    return _git(path, "rev-parse", "HEAD")


def _write_minimal_eval_report(
    run_dir: Path,
    *,
    run_date: str,
    subject_id: str = "agent_memory",
    config_group: str = "baseline_top50",
    selection_key: str = "daily-v1-422",
    cutoff: int = 50,
    score: float = 85.0,
    is_official_main: bool = True,
) -> None:
    sys.path.insert(0, str(ROOT / "tests/unit/local_mini8"))
    from dataclasses import replace
    from test_daily_report import _sample_run_data
    from daily_report import build_daily_report, write_daily_report

    run_dir.mkdir(parents=True, exist_ok=True)
    data = _sample_run_data(cutoffs=(cutoff,), primary_cutoff=cutoff)
    data = replace(
        data,
        outcomes=tuple(
            replace(o, score=score / 100.0, passed=score >= 50.0) if o.status == "succeeded" else o
            for o in data.outcomes
        ),
    )
    rep = build_daily_report(data, generated_at=f"{run_date}T08:00:00+08:00")
    s1 = rep["1_test_subject"]
    s1["subject_id"] = subject_id
    s1["run_date"] = run_date
    s1["repository"] = (
        sut_source.OFFICIAL_SUT_REPO
        if is_official_main
        else "https://gitcode.com/alice/agent-memory.git"
    )
    s1["is_official_main"] = is_official_main
    s1["is_custom_branch"] = not is_official_main
    s1["selection"]["selection_key"] = selection_key
    rep["2_config_group"]["config_group"] = config_group
    write_daily_report(rep, run_dir)


class ConsoleDailyTriggerAndForkTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bench = self.root / "bench"
        self.tasks_dir = self.root / "tasks"
        self.tasks_dir.mkdir()
        self.reports_dir = self.bench / "reports"
        self.reports_dir.mkdir(parents=True)
        self.sut = self.bench / "env" / "sut"
        self.revision = _make_sut_repo(self.sut, "official")

        # Fake daily venv python for tasks.start() preflight check.
        fake_py = self.bench / "env" / "venv" / "bin" / "python"
        fake_py.parent.mkdir(parents=True, exist_ok=True)
        fake_py.symlink_to(sys.executable)

        # Fork bare repo for local-repo tests.
        fork_work = self.root / "fork-work"
        _make_sut_repo(fork_work, "official")
        _git(fork_work, "checkout", "-qb", "feat/fork-exp")
        (fork_work / "jiuwen_memory" / "api" / "__init__.py").write_text("MARKER = 'fork-exp'\n", encoding="utf-8")
        _git(fork_work, "commit", "-qam", "fork commit")
        self.fork_sha = _git(fork_work, "rev-parse", "HEAD")
        self.fork_bare = self.root / "fork.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(fork_work), str(self.fork_bare)], check=True)

        self.server = console.ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        self.server.task_root = self.tasks_dir
        self.server.bench = self.bench
        self.server.sut = self.sut
        self.server.revision = self.revision
        self.server.credential = "test-key"
        self.server.daily_reports = self.reports_dir
        self.server.public_origin = None
        self.server.max_concurrent = 2
        self.server.allow_local_sut = True
        self.server.tags = []
        self.server.explorer_mcp = ""
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_port

    def _req(self, method: str, path: str, body: dict | None = None):
        headers = {"Host": f"127.0.0.1:{self.port}"}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw))
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp.getheader("Content-Type", ""), data

    def test_daily_trigger_defaults_and_resolve_ref_and_lock_conflict(self):
        status, _, data = self._req("GET", "/api/daily/trigger-defaults")
        self.assertEqual(status, 200)
        doc = json.loads(data)
        self.assertTrue(any(t["id"] == "agent_memory__baseline_top50" for t in doc["available_targets"]))
        self.assertEqual(doc["default_ref"], "mem2.0")

        # Fast resolve-ref against local fork bare repo
        status, _, data = self._req(
            "POST",
            "/api/daily/resolve-ref",
            {"repo_url": str(self.fork_bare), "ref": "feat/fork-exp"},
        )
        self.assertEqual(status, 200)
        resolved = json.loads(data)
        self.assertEqual(resolved["commit"], self.fork_sha)
        self.assertFalse(resolved["is_official_main"])

        # Idle active status
        status, _, data = self._req("GET", "/api/daily/runs/active")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(data)["active"])

        # Holding .daily-suite.lock returns 409 Conflict on POST /api/daily/runs.
        # Seed REAL canonical-worker/*/*/cache-events.jsonl (stage/lookups/hits/misses schema)
        # AND a competitor target using sibling _frozen_selection_* manifest + mixed result statuses!
        batch_dir = self.reports_dir / "2026-12-03_19-30-39"
        live_run = batch_dir / "agent_memory__baseline_top50"
        (live_run / "canonical-worker/h1/attempt1").mkdir(parents=True)
        (live_run / "run-status.json").write_text(
            json.dumps({"state": "running", "started_at": "2026-12-03T19:30:39+08:00"}),
            encoding="utf-8",
        )
        (live_run / "canonical-worker/h1/attempt1/cache-events.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"stage": "extract", "lookups": 1, "hits": 1, "misses": 0, "cache_status": "hit"}),
                    json.dumps({"stage": "extract", "lookups": 1, "hits": 1, "misses": 0, "cache_status": "hit"}),
                    json.dumps({"stage": "dedup.batch", "lookups": 1, "hits": 0, "misses": 1, "cache_status": "miss"}),
                    json.dumps({"stage": "embedding", "hits": 9, "misses": 1, "lookups": 10}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        frozen_dir = batch_dir / "_frozen_selection_abc12345_turn"
        frozen_dir.mkdir(parents=True)
        (frozen_dir / "mini8-selection-manifest.json").write_text(
            json.dumps({"sources": {"longmemeval": {"query_count": 4}}}),
            encoding="utf-8",
        )
        comp_run = batch_dir / "resurface__default_top50"
        (comp_run / "scores/q1/50").mkdir(parents=True)
        (comp_run / "scores/q2/50").mkdir(parents=True)
        (comp_run / "scores/q1/50/result.json").write_text(
            json.dumps({"status": "succeeded", "score": 1.0}), encoding="utf-8"
        )
        (comp_run / "scores/q2/50/result.json").write_text(
            json.dumps({"status": "failed", "score": 0.0}), encoding="utf-8"
        )
        # Also test PID-reuse guard: stale .active-daily-run.json with an alive PID (os.getpid())
        # WITHOUT .console-daily-active.lock MUST report can_stop=False and refuse /stop with 409!
        import os

        (self.reports_dir / ".active-daily-run.json").write_text(
            json.dumps({"pid": os.getpid(), "pgid": os.getpid(), "batch_id": "2026-12-03_19-30-39"}),
            encoding="utf-8",
        )

        lock_file = self.reports_dir / ".daily-suite.lock"
        with lock_file.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, _, data = self._req(
                "POST",
                "/api/daily/runs",
                {"targets": ["agent_memory__baseline_top50"], "deadline_at": "08:00"},
            )
            self.assertEqual(status, 409)
            self.assertIn("正在运行", json.loads(data)["error"])
            # Stop must refuse (409) because .console-daily-active.lock is NOT held!
            stop_st, _, _ = self._req("POST", "/api/daily/runs/stop", {})
            self.assertEqual(stop_st, 409)
            # GET /api/daily/runs/active reports active=True, real nested cache hit rates, and competitor progress!
            status2, _, data2 = self._req("GET", "/api/daily/runs/active")
            self.assertEqual(status2, 200)
            st_doc = json.loads(data2)
            self.assertTrue(st_doc["active"])
            self.assertFalse(st_doc["can_stop"])
            self.assertEqual(st_doc["batch_id"], "2026-12-03_19-30-39")
            self.assertAlmostEqual(st_doc["cache"]["llm"]["hit_rate_percent"], 66.7, places=1)
            self.assertAlmostEqual(st_doc["cache"]["embedding"]["hit_rate_percent"], 90.0, places=1)
            comp_target = next(t for t in st_doc["targets"] if t["run_name"] == "resurface__default_top50")
            self.assertTrue(comp_target["is_running"])
            self.assertEqual(comp_target["state"], "running")
            self.assertEqual(
                comp_target["jobs"]["query_eval"],
                {"total": 4, "succeeded": 1, "running": 0, "queued": 2, "failed": 1},
            )

    def test_daily_run_start_and_graceful_stop_with_fork(self):
        # Mock Popen to spawn a tiny python helper that acquires .daily-suite.lock and sleeps until SIGTERM.
        real_popen = daily_trigger.subprocess.Popen
        captured_env = {}

        def _fake_popen(cmd, **kwargs):
            if any("daily_runner.py" in str(arg) for arg in cmd):
                captured_env.update(kwargs.get("env") or {})
                script = (
                    "import fcntl, signal, sys, time; "
                    f"f = open({str(self.reports_dir / '.daily-suite.lock')!r}, 'a'); "
                    "fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); "
                    "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0)); "
                    "time.sleep(30)"
                )
                return real_popen([sys.executable, "-c", script], **{k: v for k, v in kwargs.items() if k != "cwd"})
            return real_popen(cmd, **kwargs)

        with patch.object(daily_trigger.subprocess, "Popen", side_effect=_fake_popen):
            status, _, data = self._req(
                "POST",
                "/api/daily/runs",
                {
                    "targets": ["agent_memory__baseline_top50"],
                    "sut_repo": str(self.fork_bare),
                    "sut_ref": "feat/fork-exp",
                    "sampling_preset": "smoke_8",
                    "deadline_at": "08:00",
                },
            )
        self.assertEqual(status, 202)
        started = json.loads(data)
        self.assertTrue(started["active"])
        self.assertFalse(started["is_official_main"])
        self.assertEqual(started["sut_source"]["commit"], self.fork_sha)
        env_rev = captured_env.get("MINI8_SUT_REV") or captured_env.get("_CONSOLE_MINI8_SUT_REV")
        env_non_primary = captured_env.get("MINI8_SUT_NON_PRIMARY") or captured_env.get("_CONSOLE_MINI8_SUT_NON_PRIMARY")
        env_sut = captured_env.get("MINI8_SUT") or captured_env.get("_CONSOLE_MINI8_SUT")
        self.assertEqual(env_rev, self.fork_sha)
        self.assertEqual(env_non_primary, "true")
        self.assertNotEqual(Path(env_sut).resolve(), self.sut.resolve())

        # Live status shows active & stoppable
        status, _, data = self._req("GET", "/api/daily/runs/active")
        self.assertEqual(status, 200)
        live = json.loads(data)
        self.assertTrue(live["active"])
        self.assertTrue(live["can_stop"])

        # Stop gracefully
        status, _, data = self._req("POST", "/api/daily/runs/stop", {})
        self.assertEqual(status, 200)
        stopped = json.loads(data)
        self.assertFalse(stopped["active"])

    def test_phase2_shared_ro_cache_fork_task_and_task_vs_daily_diff(self):
        cfg = deepcopy(tasks.DEFAULT)
        cfg["cache_scope"] = "shared_ro"
        cfg["sut_source"] = {"repo_url": str(self.fork_bare), "ref": "feat/fork-exp"}
        cfg["cutoff"] = 50
        # 1) Create draft with shared_ro + fork branch
        status, _, data = self._req("POST", "/api/tasks", cfg)
        self.assertEqual(status, 201)
        created = json.loads(data)
        self.assertEqual(created["config"]["cache_scope"], "shared_ro")
        self.assertEqual(created["config"]["sut_source"]["ref"], "feat/fork-exp")

        # 2) write_suite translates shared_ro into read-only cache modes
        suite = load_suite_config(tasks.write_suite(self.tasks_dir / created["id"], ROOT, created["config"]), env={})
        self.assertEqual(suite.targets[0].cache.llm_cache_mode, "read-only")
        self.assertEqual(suite.targets[0].cache.embedding_cache_mode, "read-only")

        # 3) Starting task materializes isolated checkout and passes it to worker --sut
        captured_cmd = []

        class _DummyProc:
            pid = 99999

            def wait(self):
                return 0

        real_task_popen = tasks.subprocess.Popen

        def _fake_task_popen(cmd, **kwargs):
            if "worker" in cmd and "--task-dir" in cmd:
                captured_cmd.extend(cmd)
                return _DummyProc()
            return real_task_popen(cmd, **kwargs)

        with patch.object(tasks.subprocess, "Popen", side_effect=_fake_task_popen):
            status, _, data = self._req(
                "POST",
                f"/api/tasks/{created['id']}/start",
                {"config": created["config"], "key": "secret-key"},
            )
        self.assertEqual(status, 202)
        started_task = json.loads(data)
        self.assertEqual(started_task["sut_revision"], self.fork_sha)
        worker_sut = Path(captured_cmd[captured_cmd.index("--sut") + 1]).resolve()
        self.assertNotEqual(worker_sut, self.sut.resolve())
        self.assertIn("fork-exp", (worker_sut / "jiuwen_memory/api/__init__.py").read_text())

        # 4) Seed a completed task report + official daily baseline -> verify auto-matching & /task-vs-daily-diff
        folder = self.tasks_dir / created["id"]
        tdoc = tasks.read_json(folder / "task.json")
        tdoc.update(status="succeeded", has_report=True, completed=1, score=90.0)
        tasks.write_json(folder / "task.json", tdoc)
        _write_minimal_eval_report(folder / "run", run_date="2026-12-03", score=90.0, cutoff=50)
        _write_minimal_eval_report(
            self.reports_dir / "2026-12-03_00-00-01" / "agent_memory__baseline_top50",
            run_date="2026-12-03",
            score=80.0,
            cutoff=50,
            is_official_main=True,
        )
        # Also write a newer custom fork daily report — auto-matcher must ignore it and pick the official one!
        _write_minimal_eval_report(
            self.reports_dir / "2026-12-03_15-00-00" / "agent_memory__baseline_top50",
            run_date="2026-12-03",
            score=60.0,
            cutoff=50,
            is_official_main=False,
        )

        status, _, data = self._req("GET", f"/api/tasks/{created['id']}")
        self.assertEqual(status, 200)
        detail = json.loads(data)
        matched = detail.get("matched_daily_baseline")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["date"], "2026-12-03_00-00-01")
        self.assertEqual(
            matched["diff_url"],
            f"/task-vs-daily-diff/{created['id']}/2026-12-03_00-00-01/agent_memory__baseline_top50",
        )

        # Fetch paired Diff HTML & JSON
        status, ctype, html = self._req("GET", matched["diff_url"])
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("正式日评基线", html.decode("utf-8"))

        status, ctype, jdata = self._req("GET", matched["diff_url"] + "/daily_diff.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        diff_doc = json.loads(jdata)
        self.assertAlmostEqual(diff_doc["paired_summary"]["delta_mean_score_percent"], 10.0, places=1)


if __name__ == "__main__":
    unittest.main()
