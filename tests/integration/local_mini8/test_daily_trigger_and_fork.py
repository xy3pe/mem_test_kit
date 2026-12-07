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

        # Auto-registered console task appears in /api/tasks with daily_manual tag & batch_id
        self.assertEqual(len(started.get("task_ids") or []), 1)
        t_status, _, t_data = self._req("GET", "/api/tasks")
        self.assertEqual(t_status, 200)
        listed = json.loads(t_data)
        reg = next((item for item in listed if item["id"] == started["task_ids"][0]), None)
        self.assertIsNotNone(reg)
        self.assertEqual(reg["trigger_source"], "daily_manual")
        self.assertEqual(reg["daily_batch_id"], started["batch_id"])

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

        # Bidirectional task-vs-daily diff: task as base, daily as head -> delta flips sign to -10.0!
        status, ctype, jdata_rev = self._req("GET", matched["diff_url"] + "/task-base/daily_diff.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        diff_rev = json.loads(jdata_rev)
        self.assertAlmostEqual(diff_rev["paired_summary"]["delta_mean_score_percent"], -10.0, places=1)

    def test_daily_runs_list_detail_rerun_dedup_and_official_only_filter(self):
        # Day 1 official formal run
        _write_minimal_eval_report(
            self.reports_dir / "2026-12-01" / "agent_memory__baseline_top50",
            run_date="2026-12-01",
            score=80.0,
            cutoff=50,
            is_official_main=True,
        )
        # Day 1 smoke rerun -> must be filtered out of official_only=1 and collapsed as archived_runs!
        _write_minimal_eval_report(
            self.reports_dir / "2026-12-01" / "agent_memory__baseline_top50__smoke",
            run_date="2026-12-01",
            score=55.0,
            cutoff=50,
            selection_key="mini8-v1",
            is_official_main=True,
        )
        # Day 2 custom fork suite -> kind=custom_suite, excluded from official_only=1
        _write_minimal_eval_report(
            self.reports_dir / "2026-12-02_14-00-00" / "agent_memory__baseline_top50",
            run_date="2026-12-02",
            score=70.0,
            cutoff=50,
            is_official_main=False,
        )
        # Day 3 official formal run (with a same-day older rerun)
        _write_minimal_eval_report(
            self.reports_dir / "2026-12-03_00-00-01" / "agent_memory__baseline_top50",
            run_date="2026-12-03",
            score=86.0,
            cutoff=50,
            is_official_main=True,
        )
        _write_minimal_eval_report(
            self.reports_dir / "2026-12-03_00-00-01" / "agent_memory__baseline_top50__010203",
            run_date="2026-12-03",
            score=84.0,
            cutoff=50,
            is_official_main=True,
        )

        # 1) GET /api/daily-reports?official_only=1 -> excludes fork & __smoke!
        st, _, raw = self._req("GET", "/api/daily-reports?official_only=1")
        self.assertEqual(st, 200)
        cat = json.loads(raw)
        dates = [d["date"] for d in cat["days"]]
        self.assertEqual(dates, ["2026-12-03_00-00-01", "2026-12-01"])
        day1_runs = [r["run_name"] for r in cat["days"][1]["runs"]]
        self.assertEqual(day1_runs, ["agent_memory__baseline_top50"])

        # 2) GET /api/daily/runs -> unified list with kind & rerun dedup
        st2, _, raw2 = self._req("GET", "/api/daily/runs")
        self.assertEqual(st2, 200)
        runs_doc = json.loads(raw2)
        by_id = {r["batch_id"]: r for r in runs_doc["runs"]}
        self.assertEqual(by_id["2026-12-03_00-00-01"]["kind"], "daily_routine")
        self.assertEqual(len(by_id["2026-12-03_00-00-01"]["targets"]), 1)
        self.assertEqual(len(by_id["2026-12-03_00-00-01"]["archived_runs"]), 1)
        self.assertEqual(by_id["2026-12-02_14-00-00"]["kind"], "custom_suite")
        self.assertFalse(by_id["2026-12-02_14-00-00"]["is_official_main"])
        self.assertEqual(by_id["2026-12-01"]["kind"], "daily_routine")
        self.assertEqual(by_id["2026-12-01"]["targets"][0]["run_name"], "agent_memory__baseline_top50")
        self.assertEqual(by_id["2026-12-01"]["archived_runs"][0]["run_name"], "agent_memory__baseline_top50__smoke")

        # 3) GET /api/daily/runs/<batch_id> -> links prev_official_baseline skipping fork day 2!
        st3, _, raw3 = self._req("GET", "/api/daily/runs/2026-12-03_00-00-01")
        self.assertEqual(st3, 200)
        detail = json.loads(raw3)
        prev = detail["targets"][0]["prev_official_baseline"]
        self.assertIsNotNone(prev)
        self.assertEqual(prev["batch_id"], "2026-12-01")
        self.assertIn("/daily-diffs/2026-12-01/agent_memory__baseline_top50/2026-12-03_00-00-01/", prev["diff_url"])

        # 4) Unknown batch_id -> 404
        st4, _, _ = self._req("GET", "/api/daily/runs/2099-01-01")
        self.assertEqual(st4, 404)

    def test_daily_schedule_api_and_scheduler_invariants(self):
        from datetime import datetime

        # 1) Default schedule is disabled
        status, _, data = self._req("GET", "/api/daily/schedule")
        self.assertEqual(status, 200)
        sched = json.loads(data)
        self.assertFalse(sched["enabled"])
        self.assertEqual(sched["trigger_at"], "00:00")
        self.assertEqual(sched["sut_mode"], "branch")
        self.assertEqual(sched["sut_ref"], "mem2.0")
        self.assertIsNone(sched["next_trigger_at"])

        # 2) Reject invalid trigger_at
        bad_status, _, _ = self._req(
            "POST",
            "/api/daily/schedule",
            {
                "enabled": True,
                "trigger_at": "25:99",
                "deadline_at": "08:00",
                "targets": ["agent_memory__baseline_top50"],
                "sampling_preset": "daily_422",
                "sut_mode": "local",
            },
        )
        self.assertEqual(bad_status, 400)

        # 3) Save valid schedule
        ok_status, _, ok_data = self._req(
            "POST",
            "/api/daily/schedule",
            {
                "enabled": True,
                "trigger_at": "00:00",
                "deadline_at": "08:00",
                "targets": ["agent_memory__baseline_top50", "resurface__default_top50"],
                "sampling_preset": "smoke_8",
                "sut_mode": "local",
                "update_kit": True,
                "update_sut": False,
                "update_competitors": True,
            },
        )
        self.assertEqual(ok_status, 200)
        saved = json.loads(ok_data)
        self.assertTrue(saved["enabled"])
        self.assertIsNotNone(saved["next_trigger_at"])
        self.assertEqual(saved["targets"], ["agent_memory__baseline_top50", "resurface__default_top50"])

        # 4) Scheduler clock invariants
        tz = daily_trigger.SHANGHAI_TZ
        launched_payloads = []

        def _fake_launcher(reports_root, bench, kit, sut, payload, **kwargs):
            launched_payloads.append((payload, kwargs))
            tids = daily_trigger._register_daily_console_tasks(
                kwargs["task_root"],
                reports_root,
                bench,
                kit,
                batch_id="2026-12-04_00-02-00",
                selected_ids=payload["targets"],
                sampling_preset=payload["sampling_preset"],
                sut_info={"repo_url": "", "repo_label": "openJiuwen/agent-memory", "ref": "mem2.0", "commit": self.revision, "short_commit": self.revision[:12]},
                is_custom_source=False,
                triggered_by=kwargs["triggered_by"],
                trigger_source=kwargs["trigger_source"],
                log_path=self.bench / "logs" / "sched.log",
                started_at="2026-12-04T00:02:00+08:00",
            )
            return {"batch_id": "2026-12-04_00-02-00", "task_ids": tids}

        # Before 00:00 on 2026-12-04 (i.e. 2026-12-03 23:59) -> past 2026-12-03's 00:00 window, does not trigger!
        r1 = daily_trigger.check_and_run_scheduled_daily(
            self.reports_dir, self.bench, ROOT, self.sut,
            task_root=self.tasks_dir,
            now_dt=datetime(2026, 12, 3, 23, 59, 0, tzinfo=tz),
            launcher=_fake_launcher,
        )
        self.assertFalse(r1["triggered"])
        self.assertEqual(r1["reason"], "past_grace_window")

        # Also test strict before_window with a 00:30 schedule at 00:20
        daily_trigger.save_daily_schedule(
            self.reports_dir, self.bench, ROOT,
            {
                "enabled": True, "trigger_at": "00:30", "deadline_at": "08:00",
                "targets": ["agent_memory__baseline_top50", "resurface__default_top50"],
                "sampling_preset": "smoke_8", "sut_mode": "local",
            },
            include_cron_check=False,
        )
        r_before = daily_trigger.check_and_run_scheduled_daily(
            self.reports_dir, self.bench, ROOT, self.sut,
            task_root=self.tasks_dir,
            now_dt=datetime(2026, 12, 4, 0, 20, 0, tzinfo=tz),
            launcher=_fake_launcher,
        )
        self.assertFalse(r_before["triggered"])
        self.assertEqual(r_before["reason"], "before_window")
        # Restore 00:00 trigger for the remaining assertions
        daily_trigger.save_daily_schedule(
            self.reports_dir, self.bench, ROOT,
            {
                "enabled": True, "trigger_at": "00:00", "deadline_at": "08:00",
                "targets": ["agent_memory__baseline_top50", "resurface__default_top50"],
                "sampling_preset": "smoke_8", "sut_mode": "local",
            },
            include_cron_check=False,
        )

        # Past grace window (daytime restart) -> never misfires!
        r2 = daily_trigger.check_and_run_scheduled_daily(
            self.reports_dir, self.bench, ROOT, self.sut,
            task_root=self.tasks_dir,
            now_dt=datetime(2026, 12, 4, 9, 30, 0, tzinfo=tz),
            launcher=_fake_launcher,
        )
        self.assertEqual(r2["reason"], "past_grace_window")

        # Inside 00:00..00:15 window -> triggers once and registers 2 scheduled tasks!
        r3 = daily_trigger.check_and_run_scheduled_daily(
            self.reports_dir, self.bench, ROOT, self.sut,
            task_root=self.tasks_dir,
            now_dt=datetime(2026, 12, 4, 0, 2, 0, tzinfo=tz),
            launcher=_fake_launcher,
        )
        self.assertTrue(r3["triggered"])
        self.assertEqual(len(r3["task_ids"]), 2)
        self.assertEqual(launched_payloads[0][1]["trigger_source"], "daily_schedule")
        self.assertEqual(launched_payloads[0][1]["triggered_by"], "daily-schedule")

        # Simulate suite running -> target 1 is running/queued without FileNotFoundError on dangling symlinks,
        # and once target 1 writes daily_eval_report.json, inspect_task reconciles it to succeeded!
        lock_file = self.reports_dir / ".daily-suite.lock"
        with lock_file.open("a") as suite_lock:
            fcntl.flock(suite_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            t1_folder = self.tasks_dir / r3["task_ids"][0]
            t2_folder = self.tasks_dir / r3["task_ids"][1]
            t2_state = tasks.inspect_task(t2_folder, reports_root=self.reports_dir)
            self.assertEqual(t2_state["status"], "queued")
            self.assertEqual(t2_state["trigger_source"], "daily_schedule")
            self.assertEqual(t2_state["daily_batch_id"], "2026-12-04_00-02-00")

            _write_minimal_eval_report(
                self.reports_dir / "2026-12-04_00-02-00" / "agent_memory__baseline_top50",
                run_date="2026-12-04",
                score=85.5,
                cutoff=50,
            )
            t1_done = tasks.inspect_task(t1_folder, reports_root=self.reports_dir)
            self.assertTrue(t1_done["has_report"])
            self.assertAlmostEqual(t1_done["score"], 85.5, places=1)

        # Re-evaluating at 00:05 same day (e.g. after console restart) -> never duplicates!
        r4 = daily_trigger.check_and_run_scheduled_daily(
            self.reports_dir, self.bench, ROOT, self.sut,
            task_root=self.tasks_dir,
            now_dt=datetime(2026, 12, 4, 0, 5, 0, tzinfo=tz),
            launcher=_fake_launcher,
        )
        self.assertFalse(r4["triggered"])
        self.assertEqual(r4["reason"], "already_triggered_today")
        self.assertEqual(len(launched_payloads), 1)

        # Next day when busy -> records skipped_busy cleanly
        def _busy_launcher(*args, **kwargs):
            raise tasks.Conflict("busy")

        r5 = daily_trigger.check_and_run_scheduled_daily(
            self.reports_dir, self.bench, ROOT, self.sut,
            task_root=self.tasks_dir,
            now_dt=datetime(2026, 12, 5, 0, 1, 0, tzinfo=tz),
            launcher=_busy_launcher,
        )
        self.assertFalse(r5["triggered"])
        self.assertEqual(r5["reason"], "busy")
        sched_after = daily_trigger.get_daily_schedule(
            self.reports_dir, self.bench, ROOT, include_cron_check=False
        )
        self.assertEqual(sched_after["last_status"], "skipped_busy")
        self.assertEqual(sched_after["last_triggered_date"], "2026-12-05")

    def test_routine_configs_unified_lifecycle_suite_materialization_and_competitor_links(self):
        # 1) Seed default routine configs once (4 enabled targets from daily_suite.yml)
        seeded = tasks.ensure_default_routine_configs(self.tasks_dir, self.bench, ROOT, allow_local_sut=True)
        self.assertEqual(len(seeded), 4)
        seeded_tids = [t["routine_target_id"] for t in seeded]
        self.assertEqual(
            seeded_tids,
            [
                "agent_memory__baseline_top50",
                "agent_memory__infer_false_keyword_top50",
                "resurface__default_top50",
                "mnemotree__default_top50",
            ],
        )

        # 2) Trigger defaults & schedule reflect routine configs from console-tasks
        st, _, raw = self._req("GET", "/api/daily/trigger-defaults")
        self.assertEqual(st, 200)
        td = json.loads(raw)
        self.assertTrue(td["routine_managed"])
        self.assertEqual([t["id"] for t in td["available_targets"]], seeded_tids)
        self.assertTrue(all(t.get("task_id") for t in td["available_targets"]))

        # 3) Create a custom routine config via POST /api/tasks (the exact "新建配置" flow)
        custom_cfg = {
            **tasks.DEFAULT,
            "name": "Agent Memory · 自定义例行",
            "sample": "mini",
            "cutoff": 20,
            "workers": 4,
            "infer": True,
            "classifier": "llm",
            "cache_scope": "shared",
            "backend_mode": "ephemeral-docker",
            "environment": tasks.environments.default_environment("agent_memory", self.bench),
            "daily_routine": True,
        }
        st, _, raw = self._req("POST", "/api/tasks", custom_cfg)
        self.assertEqual(st, 201, raw)
        created = json.loads(raw)
        self.assertTrue(created["daily_routine"])
        self.assertEqual(created["status"], "draft")
        custom_tid = created["routine_target_id"]

        # Schedule and trigger-defaults now include the newly created routine config
        st, _, raw = self._req("GET", "/api/daily/trigger-defaults")
        self.assertEqual(st, 200)
        self.assertIn(custom_tid, [t["id"] for t in json.loads(raw)["available_targets"]])

        # 4) Toggle routine off -> stays as editable draft, removed from routine targets
        st, _, raw = self._req("POST", f"/api/tasks/{created['id']}/routine", {"enabled": False})
        self.assertEqual(st, 200, raw)
        self.assertFalse(json.loads(raw)["daily_routine"])
        st, _, raw = self._req("GET", "/api/daily/trigger-defaults")
        self.assertNotIn(custom_tid, [t["id"] for t in json.loads(raw)["available_targets"]])

        # Toggle back on -> re-appears
        st, _, raw = self._req("POST", f"/api/tasks/{created['id']}/routine", {"enabled": True})
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["daily_routine"])

        # 5) Materialize frozen suite.json from routine configs (verifying custom params + 0755 perms)
        avail = daily_trigger.available_daily_targets(ROOT, task_root=self.tasks_dir)
        by_id = {item["id"]: item for item in avail}
        batch_dir = self.reports_dir / "2026-12-06_00-00-00"
        suite_path = daily_trigger._materialize_routine_suite(
            batch_dir,
            ROOT,
            [by_id[custom_tid], by_id["resurface__default_top50"]],
        )
        self.assertTrue(suite_path.is_file())
        self.assertEqual(batch_dir.stat().st_mode & 0o777, 0o755)
        frozen_suite = json.loads(suite_path.read_text(encoding="utf-8"))
        t_by_id = {t["id"]: t for t in frozen_suite["targets"]}
        self.assertEqual(t_by_id[custom_tid]["primary_cutoff"], 20)
        self.assertEqual(t_by_id[custom_tid]["workers"], 4)
        self.assertEqual(t_by_id[custom_tid]["system_params"]["infer"], True)
        self.assertEqual(t_by_id[custom_tid]["system_params"]["classifier"], "llm")
        self.assertEqual(t_by_id["resurface__default_top50"]["config_group"], "resurface_default_top50")

        # 6) Competitor bridged task symlink points to actual `<subject>__<config_group>` dir
        tids = daily_trigger._register_daily_console_tasks(
            self.tasks_dir,
            self.reports_dir,
            self.bench,
            ROOT,
            batch_id="2026-12-06_00-00-00",
            selected_ids=["resurface__default_top50"],
            sampling_preset="daily_422",
            sut_info={"repo_url": "", "repo_label": "openJiuwen/agent-memory", "ref": "mem2.0", "commit": self.revision, "short_commit": self.revision[:12]},
            is_custom_source=False,
            triggered_by="daily-schedule",
            trigger_source="daily_schedule",
            log_path=self.bench / "logs" / "routine.log",
            started_at="2026-12-06T00:00:00+08:00",
            selected_target_specs={"resurface__default_top50": by_id["resurface__default_top50"]},
        )
        self.assertEqual(len(tids), 1)
        reg_folder = self.tasks_dir / tids[0]
        self.assertEqual(
            (reg_folder / "run").resolve(strict=False),
            (batch_dir / "resurface__resurface_default_top50").resolve(),
        )
        linked = daily_trigger._linked_console_tasks_map(self.tasks_dir)
        self.assertEqual(
            linked[("2026-12-06_00-00-00", "resurface__resurface_default_top50")]["task_id"],
            tids[0],
        )

        # 7) Delete draft routine config -> removed cleanly and NOT re-seeded on next ensure_default_routine_configs
        st, _, raw = self._req("POST", f"/api/tasks/{created['id']}/delete", {})
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["deleted"])
        remaining = tasks.ensure_default_routine_configs(self.tasks_dir, self.bench, ROOT, allow_local_sut=True)
        self.assertEqual(len(remaining), 4)
        self.assertNotIn(created["id"], [t["id"] for t in remaining])

    def test_daily_trend_excludes_smoke_prioritizes_422_and_embed_features(self):
        from daily_runner import build_daily_trend
        from daily_trend_html import render_daily_trend_html

        rep_root = self.root / "trend-reports"
        rep_root.mkdir()
        # 1) Smoke 8-question run on official mem2.0 (must NOT enter primary_rows)
        smoke_dir = rep_root / "2026-12-03_10-00-00" / "agent_memory__smoke_8"
        _write_minimal_eval_report(
            smoke_dir,
            run_date="2026-12-03",
            selection_key="mini8-smoke-8",
            config_group="baseline_top50",
            score=99.0,
            is_official_main=True,
        )
        # 2) Two official 422-question runs across two dates (patch planned/succeeded to 422)
        for dt, run_date, score in (
            ("2026-12-03_00-00-00", "2026-12-03", 72.5),
            ("2026-12-04_00-00-00", "2026-12-04", 74.0),
        ):
            d = rep_root / dt / "agent_memory__baseline_top50"
            _write_minimal_eval_report(
                d,
                run_date=run_date,
                selection_key="daily-v1-422-sha",
                config_group="baseline_top50",
                score=score,
                is_official_main=True,
            )
            rp = d / "daily_eval_report.json"
            doc = json.loads(rp.read_text(encoding="utf-8"))
            acc = doc["3_question_results_and_accuracy"]["overall_accuracy"]
            acc["planned_questions"] = 422
            acc["succeeded_questions"] = 422
            rp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

        # 3) Custom-branch archived run (must NOT leak into official primary or incomplete toggle)
        custom_dir = rep_root / "2026-12-04_00-00-00" / "agent_memory__fork_exp"
        _write_minimal_eval_report(
            custom_dir,
            run_date="2026-12-04",
            selection_key="daily-v1-422-sha",
            config_group="fork_exp",
            score=50.0,
            is_official_main=False,
        )

        trend = build_daily_trend(rep_root)
        primary_keys = [r["selection_key"] for r in trend["primary_rows"]]
        self.assertEqual(len(primary_keys), 2)
        self.assertTrue(all("daily-v1-422" in k for k in primary_keys))
        self.assertTrue(all("smoke" not in str(r.get("run_dir", "")) for r in trend["primary_rows"]))

        html = render_daily_trend_html(trend)
        self.assertIn("auto-scale-y", html)
        self.assertIn("embed-hide", html)
        self.assertIn("对比上期 Diff", html)
        self.assertIn("!r.is_custom_branch && !r.is_smoke", html)
        # Smoke selection key must NOT appear in the formal selection_keys dropdown
        self.assertNotIn("mini8-smoke-8", html.split("var DATA = ")[1].split("selection_keys")[1][:120])
        # Brand-new non-smoke official pool whose first run hit 8h timebox (archived only) MUST appear in selection_keys
        trend_with_new_pool = dict(trend)
        trend_with_new_pool["archived_rows"] = list(trend["archived_rows"]) + [
            {
                "run_date": "2026-12-05",
                "selection_key": "daily-v2-500-timebox",
                "is_complete": False,
                "is_smoke": False,
                "is_custom_branch": False,
                "subject_id": "agent_memory",
                "config_group": "baseline_top50",
            }
        ]
        html_new_pool = render_daily_trend_html(trend_with_new_pool)
        self.assertIn("daily-v2-500-timebox", html_new_pool.split("selection_keys")[1][:180])

        # Verify report math, 25-row default pagination, collapsible diff/summary sections & shared labels
        from daily_report import _accuracy_summary_for_outcomes, CutoffOutcome, render_daily_report_html
        from daily_summary import _load_previous_complete_scores, build_daily_summary, render_daily_summary_html
        from daily_diff import diff_runs, render_daily_diff_html, FAMILY_LABELS

        self.assertIn("instruction_compliance", FAMILY_LABELS)
        self.assertIn("multi_fact_synthesis", FAMILY_LABELS)
        # Missing outcomes must not be double-counted in incomplete_questions
        missing_outcomes = [
            CutoffOutcome(
                source_id="longmemeval", query_id=f"q{i}", history_id=f"h{i}", top_k=50,
                status="missing", score=None, passed=None, metric_name="acc",
            )
            for i in range(10)
        ]
        acc_summary = _accuracy_summary_for_outcomes(missing_outcomes, planned_count=10)
        self.assertEqual(acc_summary["incomplete_questions"], 10)

        # Single report HTML defaults to 25 rows/page and renders query_total_seconds
        rep_doc = json.loads((rep_root / "2026-12-04_00-00-00" / "agent_memory__baseline_top50" / "daily_eval_report.json").read_text(encoding="utf-8"))
        rep_html = render_daily_report_html(rep_doc)
        self.assertIn('<option value="25" selected>25 条</option>', rep_html)
        self.assertIn("pageSize: 25", rep_html)

        # Summary previous complete score ignores smoke and custom-branch runs, and folds section 5
        prev_scores = _load_previous_complete_scores(rep_root, before_date="2026-12-04")
        self.assertIn(("agent_memory", "baseline_top50", "daily-v1-422-sha"), prev_scores)
        self.assertFalse(any("smoke" in k[2] for k in prev_scores))
        sum_doc = build_daily_summary(rep_root / "2026-12-04_00-00-00")
        sum_html = render_daily_summary_html(sum_doc)
        self.assertIn('id="g1-s5-box"', sum_html)
        self.assertIn("pageSize: 25", sum_html)

        # Diff report folds section 3 with 25-row pager and Chinese direction labels
        diff_doc = diff_runs(
            rep_root / "2026-12-03_00-00-00" / "agent_memory__baseline_top50",
            rep_root / "2026-12-04_00-00-00" / "agent_memory__baseline_top50",
        )
        diff_html = render_daily_diff_html(diff_doc)
        self.assertIn('id="sec-q-box"', diff_html)
        self.assertIn('<option value="25" selected>25 条</option>', diff_html)
        self.assertIn("pageSize = 25", diff_html)

    def test_daily_runs_and_schedule_deduplicate_targets_and_cache_progress_and_events(self) -> None:
        from unittest.mock import patch

        reports = self.root / "perf-reports"
        task_root = self.root / "perf-tasks"
        bench = self.root / "perf-bench"
        reports.mkdir()
        task_root.mkdir()
        (bench / "cache").mkdir(parents=True)

        # Historical interrupted competitor run with scores/
        run_dir = reports / "2026-12-01" / "resurface__default"
        (run_dir / "scores" / "q1" / "50").mkdir(parents=True)
        (run_dir / "run-spec.json").write_text(json.dumps({
            "target_id": "resurface__default",
            "subject": {"subject_id": "resurface", "subject_name": "Resurface"},
            "config_group": {"name": "default", "primary_cutoff": 50},
        }), encoding="utf-8")
        (run_dir / "run-status.json").write_text(json.dumps({"state": "interrupted"}), encoding="utf-8")
        (run_dir / "scores" / "q1" / "50" / "result.json").write_text(
            json.dumps({"status": "succeeded", "score": 1.0}), encoding="utf-8"
        )

        # 1) list_daily_runs & get_daily_schedule call available_daily_targets only ONCE each
        with patch(
            "evaluation.control.daily_trigger.available_daily_targets",
            wraps=daily_trigger.available_daily_targets,
        ) as avail_spy:
            daily_trigger.list_daily_runs(reports, bench, ROOT, task_root=task_root)
            self.assertEqual(avail_spy.call_count, 1)
            avail_spy.reset_mock()
            daily_trigger.get_daily_schedule(
                reports, bench, ROOT, task_root=task_root, include_cron_check=False
            )
            self.assertEqual(avail_spy.call_count, 1)

        # 2) Historical competitor score scan is cached and invalidates when a new question dir appears
        daily_trigger._read_competitor_progress_cached.cache_clear()
        with patch(
            "evaluation.control.daily_trigger._scan_competitor_scores",
            wraps=daily_trigger._scan_competitor_scores,
        ) as scan_spy:
            p1 = daily_trigger._read_job_progress(run_dir, allow_dir_cache=True)
            p2 = daily_trigger._read_job_progress(run_dir, allow_dir_cache=True)
            self.assertEqual(p1["query_eval"]["succeeded"], 1)
            self.assertEqual(p2["query_eval"]["succeeded"], 1)
            self.assertEqual(scan_spy.call_count, 1)

            (run_dir / "scores" / "q2" / "50").mkdir(parents=True)
            (run_dir / "scores" / "q2" / "50" / "result.json").write_text(
                json.dumps({"status": "succeeded", "score": 1.0}), encoding="utf-8"
            )
            p3 = daily_trigger._read_job_progress(run_dir, allow_dir_cache=True)
            self.assertEqual(p3["query_eval"]["succeeded"], 2)
            self.assertEqual(scan_spy.call_count, 2)

        # 3) _read_cache_summary caches per-file parsing and reads appended events incrementally
        events = run_dir / "cache-events.jsonl"
        events.write_text(json.dumps({"stage": "qa", "cache_status": "hit"}) + "\n", encoding="utf-8")
        daily_trigger._CACHE_EVENT_FILE_STATE.clear()
        s1 = daily_trigger._read_cache_summary(run_dir)
        s2 = daily_trigger._read_cache_summary(run_dir)
        self.assertEqual(s1["llm"]["hits"], 1)
        self.assertEqual(s2["llm"]["hits"], 1)
        self.assertIn(str(events), daily_trigger._CACHE_EVENT_FILE_STATE)
        offset_after_first = daily_trigger._CACHE_EVENT_FILE_STATE[str(events)]["offset"]
        with events.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"stage": "qa", "cache_status": "miss"}) + "\n")
        s3 = daily_trigger._read_cache_summary(run_dir)
        self.assertEqual(s3["llm"]["total"], 2)
        self.assertEqual(s3["llm"]["hits"], 1)
        self.assertGreater(daily_trigger._CACHE_EVENT_FILE_STATE[str(events)]["offset"], offset_after_first)

    def test_cache_event_capacity_finished_target_shortcut_and_competitor_live_started_at(self):
        # 1) Cache-event state table must hold a full multi-target batch (>1024 files) without FIFO thrashing
        self.assertGreaterEqual(daily_trigger._CACHE_EVENT_STATE_MAX, 8192)
        many_dir = self.root / "many-cache-events"
        for i in range(1100):
            p = many_dir / "canonical-worker" / "query_eval" / f"q{i:04d}" / "cache-events.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('{"stage":"qa","cache_status":"hit"}\n', encoding="utf-8")
        daily_trigger._CACHE_EVENT_FILE_STATE.clear()
        first = daily_trigger._read_cache_summary(many_dir)
        self.assertEqual(first["llm"]["total"], 1100)
        with patch(
            "evaluation.control.daily_trigger._accumulate_cache_event_lines",
            side_effect=AssertionError("must not re-parse unchanged files on second poll"),
        ):
            second = daily_trigger._read_cache_summary(many_dir)
        self.assertEqual(second["llm"]["total"], 1100)

        # 2) Completed target inside an active batch uses daily_eval_report.json cache stats without scanning cache-events
        batch_dir = self.root / "2026-12-07_16-41-07"
        done_dir = batch_dir / "agent_memory__baseline_top50"
        _write_minimal_eval_report(
            done_dir,
            run_date="2026-12-07",
            selection_key="mini8-extended-422",
            score=58.68,
            config_group="baseline_top50",
        )
        rep_path = done_dir / "daily_eval_report.json"
        rep_doc = json.loads(rep_path.read_text(encoding="utf-8"))
        rep_doc["6_cache_hit_rate_stats"] = {
            "llm_cache": {"hits": 999, "lookups": 1000, "hit_rate_percent": 99.9},
            "embedding_cache": {"item_hits": 500, "item_lookups": 500, "item_hit_rate_percent": 100.0},
        }
        rep_path.write_text(json.dumps(rep_doc), encoding="utf-8")
        (done_dir / "cache-events.jsonl").write_text('{"stage":"qa","cache_status":"miss"}\n', encoding="utf-8")
        daily_trigger._read_daily_report_summary_cached.cache_clear()
        with patch(
            "evaluation.control.daily_trigger._read_cache_summary",
            side_effect=AssertionError("completed target with report must not scan cache-events.jsonl"),
        ):
            inspected = daily_trigger._inspect_target_dir(done_dir, suite_active=True)
        self.assertEqual(inspected["cache"]["llm"]["hit_rate_percent"], 99.9)
        self.assertEqual(inspected["cache"]["embedding"]["hit_rate_percent"], 100.0)

        # 3) Running competitor target without run-status.json / scores/ still resolves started_at & planned count
        frozen_dir = batch_dir / "_frozen_selection_demo"
        frozen_dir.mkdir(parents=True)
        (frozen_dir / "mini8-selection-manifest.json").write_text(
            json.dumps({"sources": {"longmemeval": {"query_count": 70}, "beam": {"query_count": 352}}}),
            encoding="utf-8",
        )
        comp_dir = batch_dir / "mnemotree__mnemotree_default_top50"
        comp_dir.mkdir(parents=True)
        (comp_dir / "run-spec.json").write_text(
            json.dumps({
                "target_id": "mnemotree__mnemotree_default_top50",
                "frozen_dir": str(frozen_dir),
                "subject": {"subject_id": "mnemotree", "subject_name": "mnemotree", "commit": "6571649e7006"},
                "config_group": {"name": "mnemotree_default_top50", "primary_cutoff": 50},
            }),
            encoding="utf-8",
        )
        (comp_dir / "identity.json").write_text(
            json.dumps({"system": "mnemotree", "subject_id": "mnemotree"}),
            encoding="utf-8",
        )
        comp_insp = daily_trigger._inspect_target_dir(comp_dir, suite_active=True)
        self.assertTrue(comp_insp["is_running"])
        self.assertTrue(comp_insp["started_at"])
        self.assertEqual(comp_insp["jobs"]["query_eval"]["total"], 422)
        self.assertEqual(comp_insp["jobs"]["query_eval"]["succeeded"], 0)

        entry = daily_trigger._build_batch_target_entry(
            "2026-12-07_16-41-07",
            comp_dir,
            suite_active=True,
            linked_map={},
            preinspected=comp_insp,
        )
        self.assertEqual(entry["status"], "running")
        self.assertTrue(entry["started_at"])
        self.assertEqual(entry["planned"], 422)
        self.assertEqual(entry["succeeded"], 0)

        # timing.json started_at takes precedence over identity.json mtime when written
        (comp_dir / "timing.json").write_text(
            json.dumps({"started_at": "2026-12-07T20:43:32+08:00"}),
            encoding="utf-8",
        )
        comp_insp2 = daily_trigger._inspect_target_dir(comp_dir, suite_active=True)
        self.assertEqual(comp_insp2["started_at"], "2026-12-07T20:43:32+08:00")

    def test_official_mem2_launch_fetches_latest_remote_when_sut_has_origin(self):
        # Add an origin remote to self.sut (simulating production env/sut) so default mem2.0
        # must resolve latest remote commit instead of silently reusing stale local env/sut.
        _git(self.sut, "remote", "add", "origin", sut_source.OFFICIAL_SUT_REPO)
        self.assertTrue(sut_source.has_remote_origin(self.sut))

        newer_checkout = self.root / "sut-latest-checkout"
        newer_sha = _make_sut_repo(newer_checkout, "official-newer")
        self.assertNotEqual(newer_sha, self.revision)

        fake_resolved = {
            "repo_url": sut_source.OFFICIAL_SUT_REPO,
            "sut_repo": sut_source.OFFICIAL_SUT_REPO,
            "repo_label": "openJiuwen/agent-memory",
            "ref": sut_source.OFFICIAL_SUT_BRANCH,
            "sut_branch": sut_source.OFFICIAL_SUT_BRANCH,
            "sut_mr": "",
            "normalized_ref": f"refs/heads/{sut_source.OFFICIAL_SUT_BRANCH}",
            "commit": newer_sha,
            "short_commit": newer_sha[:12],
            "subject": "latest mem2.0 merge",
            "committed_at": "2026-12-07T21:00:00+08:00",
            "checkout_dir": str(newer_checkout),
            "is_official_main": True,
            "deps_changed": False,
            "deps_warning": "",
        }

        class _FakeProc:
            pid = 424242

            def poll(self):
                return None

            def wait(self):
                return 0

        # 1) Batch/daily launch resolves latest official mem2.0 and passes its isolated checkout & commit
        with (
            patch.object(sut_source, "resolve_sut_source", return_value=fake_resolved) as res_spy,
            patch.object(daily_trigger.subprocess, "Popen", return_value=_FakeProc()) as popen_spy,
        ):
            started = daily_trigger.start_daily_run(
                self.reports_dir,
                self.bench,
                ROOT,
                self.sut,
                {
                    "targets": ["agent_memory__baseline_top50"],
                    "sampling_preset": "smoke_8",
                    "sut_repo": sut_source.OFFICIAL_SUT_REPO,
                    "sut_ref": sut_source.OFFICIAL_SUT_BRANCH,
                },
                task_root=self.tasks_dir,
                allow_local=True,
            )
        res_spy.assert_called_once()
        self.assertEqual(res_spy.call_args.args[1], sut_source.OFFICIAL_SUT_REPO)
        self.assertEqual(res_spy.call_args.args[2], sut_source.OFFICIAL_SUT_BRANCH)
        self.assertEqual(started["sut_source"]["commit"], newer_sha)
        popen_env = popen_spy.call_args.kwargs["env"]
        self.assertEqual(popen_env.get("MINI8_SUT") or popen_env.get("_CONSOLE_MINI8_SUT"), str(newer_checkout))
        self.assertEqual(popen_env.get("MINI8_SUT_REV") or popen_env.get("_CONSOLE_MINI8_SUT_REV"), newer_sha)

        # Release batch lock before testing single-task start
        (self.reports_dir / daily_trigger._CONSOLE_ACTIVE_LOCK_FILENAME).unlink(missing_ok=True)
        (self.reports_dir / daily_trigger._STATE_FILENAME).unlink(missing_ok=True)

        # 2) Standalone single-task launch also resolves latest official mem2.0
        task = tasks.create(
            self.tasks_dir,
            {
                **tasks.DEFAULT,
                "name": "single-official-latest",
                "sample": "mini",
                "endpoint": "https://api.example.com/v1",
                "model": "gpt-4o-mini",
                "environment": tasks.environments.default_environment("agent_memory", self.bench),
            },
            self.bench,
            allow_local_sut=True,
        )
        folder = self.tasks_dir / task["id"]
        with (
            patch.object(sut_source, "resolve_sut_source", return_value=fake_resolved) as single_res,
            patch.object(tasks.subprocess, "Popen", return_value=_FakeProc()) as single_popen,
        ):
            running = tasks.start(
                folder,
                ROOT / "local-mini8/console.py",
                "cred-key",
                self.bench,
                task["config"],
                self.sut,
                self.revision,
                allow_local_sut=True,
            )
        single_res.assert_called_once()
        self.assertEqual(running["sut_revision"], newer_sha)
        self.assertEqual(running["sut_source_resolved"]["commit"], newer_sha)
        cmd_args = single_popen.call_args.args[0]
        self.assertIn(str(newer_checkout), cmd_args)


if __name__ == "__main__":
    unittest.main()
