"""Integration tests for fail-closed daily repository auto-updater (`daily_update.py`)."""

from __future__ import annotations

import fcntl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_runner import main as runner_main  # noqa: E402
from daily_update import update_repositories  # noqa: E402
from suite_config import load_suite_config  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_with_commit(
    root: Path, name: str, *, branch: str = "main", content: str = "v1\n"
) -> tuple[Path, Path, str]:
    """Create a bare origin repo + a seed working clone with one commit."""
    bare = root / f"{name}.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", f"--initial-branch={branch}")

    seed = root / f"{name}_seed"
    subprocess.run(
        ["git", "clone", str(bare), str(seed)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test User")
    (seed / "README.md").write_text(content, encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", "-u", "origin", branch)
    sha = _git(seed, "rev-parse", "HEAD")
    return bare, seed, sha


def _push_new_commit(seed: Path, *, branch: str, content: str, msg: str) -> str:
    (seed / "README.md").write_text(content, encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", msg)
    _git(seed, "push", "origin", branch)
    return _git(seed, "rev-parse", "HEAD")


class DailyUpdateTests(unittest.TestCase):
    def test_update_kit_sut_and_competitors_with_dry_run_idempotency_and_reinstall(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports_root = root / "reports"
            work_dir = root / "env"
            venv_py = work_dir / "venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

            # Set up local bare origins for kit (master), sut (mem2.0), resurface (main)
            kit_origin, kit_seed, kit_v1 = _init_bare_with_commit(
                root, "kit", branch="master"
            )
            sut_origin, sut_seed, sut_v1 = _init_bare_with_commit(
                root, "sut", branch="mem2.0"
            )
            comp_origin, comp_seed, comp_v1 = _init_bare_with_commit(
                root, "Resurface", branch="main"
            )

            kit_local = root / "mem_test_kit"
            sut_local = work_dir / "sut"
            subprocess.run(
                ["git", "clone", "-b", "master", str(kit_origin), str(kit_local)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "clone", "-b", "mem2.0", str(sut_origin), str(sut_local)],
                check=True,
                capture_output=True,
            )

            # Minimal suite config pointing competitor to local bare origin
            suite_yml = root / "suite.yml"
            suite_yml.write_text(
                f"""
suite_version: 1
timezone: Asia/Shanghai
defaults:
  sampling_config: {MINI8_DIR / 'sampling.yml'}
  cutoffs: [50]
  primary_cutoff: 50
  workers: 1
  llm:
    model: test-llm
    endpoint: http://127.0.0.1:8000/v1
  embedding:
    model: test-emb
    endpoint: http://127.0.0.1:11434/v1
    dimensions: 1024
  cache:
    llm_cache_mode: read-write
    embedding_cache_mode: read-write
targets:
  - id: agent_memory__baseline_top50
    enabled: true
    subject_id: agent_memory
    subject_name: Agent Memory
    subject_type: agent_memory
    repository: {sut_origin}
    config_group: baseline_top50
    cutoffs: [50]
    primary_cutoff: 50
    system_params:
      infer: true
      classifier: llm
  - id: resurface__default_top50
    enabled: true
    subject_id: resurface
    subject_name: Resurface
    subject_type: competitor
    repository: {comp_origin}
    config_group: resurface_default_top50
    cutoffs: [50]
    primary_cutoff: 50
    system_params:
      adapter: Resurface
""",
                encoding="utf-8",
            )
            suite = load_suite_config(suite_yml)

            # Push new commits to all origins
            kit_v2 = _push_new_commit(kit_seed, branch="master", content="v2\n", msg="kit v2")
            sut_v2 = _push_new_commit(sut_seed, branch="mem2.0", content="v2\n", msg="sut v2")
            comp_v2 = _push_new_commit(comp_seed, branch="main", content="v2\n", msg="comp v2")

            reinstall_cmds: list[list[str]] = []

            def fake_run(cmd, *, cwd=None):
                cmd_list = list(cmd)
                if any("pip" in part for part in cmd_list):
                    reinstall_cmds.append(cmd_list)
                    return subprocess.CompletedProcess(cmd_list, 0, stdout="ok", stderr="")
                return subprocess.run(
                    cmd_list,
                    cwd=str(cwd) if cwd is not None else None,
                    capture_output=True,
                    text=True,
                    check=False,
                )

            # 1. Dry-run reports planned updates without modifying HEAD or cloning competitor
            dry = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=False,
                kit_dir=kit_local,
                sut_dir=sut_local,
                work_dir=work_dir,
                sut_branch="mem2.0",
                sut_repo_url=str(sut_origin),
                run_cmd=fake_run,
                env={},
            )
            self.assertTrue(dry["ok"])
            self.assertEqual(dry["kit"]["status"], "would_update")
            self.assertEqual(dry["sut"]["status"], "would_update")
            self.assertEqual(dry["competitors"][0]["status"], "would_clone")
            self.assertEqual(_git(kit_local, "rev-parse", "HEAD"), kit_v1)
            self.assertEqual(_git(sut_local, "rev-parse", "HEAD"), sut_v1)
            self.assertFalse((work_dir / "Resurface").exists())
            self.assertEqual(reinstall_cmds, [])

            # 2. Apply updates kit + sut (+ reinstalls venv) and clones competitor to latest
            applied = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=True,
                kit_dir=kit_local,
                sut_dir=sut_local,
                work_dir=work_dir,
                sut_branch="mem2.0",
                sut_repo_url=str(sut_origin),
                run_cmd=fake_run,
                env={},
            )
            self.assertTrue(applied["ok"])
            self.assertEqual(applied["errors"], [])
            self.assertEqual(applied["kit"]["new_sha"], kit_v2)
            self.assertEqual(applied["sut"]["new_sha"], sut_v2)
            self.assertTrue(applied["sut"]["venv_reinstalled"])
            self.assertEqual(len(reinstall_cmds), 1)
            self.assertEqual(_git(kit_local, "rev-parse", "HEAD"), kit_v2)
            self.assertEqual(_git(sut_local, "rev-parse", "HEAD"), sut_v2)
            self.assertEqual(applied["competitors"][0]["status"], "cloned")
            self.assertEqual(applied["competitors"][0]["new_sha"], comp_v2)
            self.assertEqual(_git(work_dir / "Resurface", "rev-parse", "HEAD"), comp_v2)

            # 3. Re-running when already up to date skips reinstall cleanly
            again = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=True,
                kit_dir=kit_local,
                sut_dir=sut_local,
                work_dir=work_dir,
                sut_branch="mem2.0",
                sut_repo_url=str(sut_origin),
                run_cmd=fake_run,
                env={},
            )
            self.assertTrue(again["ok"])
            self.assertEqual(again["kit"]["status"], "up_to_date")
            self.assertEqual(again["sut"]["status"], "up_to_date")
            self.assertFalse(again["sut"]["venv_reinstalled"])
            self.assertEqual(again["competitors"][0]["status"], "up_to_date")
            self.assertEqual(len(reinstall_cmds), 1)

            # 4. Competitor receives a new commit -> updates cleanly
            comp_v3 = _push_new_commit(comp_seed, branch="main", content="v3\n", msg="comp v3")
            comp_upd = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=True,
                kit_dir=kit_local,
                sut_dir=sut_local,
                work_dir=work_dir,
                sut_branch="mem2.0",
                sut_repo_url=str(sut_origin),
                run_cmd=fake_run,
                env={},
            )
            self.assertTrue(comp_upd["ok"])
            self.assertEqual(comp_upd["competitors"][0]["status"], "updated")
            self.assertEqual(comp_upd["competitors"][0]["new_sha"], comp_v3)
            self.assertEqual(_git(work_dir / "Resurface", "rev-parse", "HEAD"), comp_v3)

    def test_fail_closed_on_dirty_tree_and_active_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports_root = root / "reports"
            reports_root.mkdir(parents=True)
            work_dir = root / "env"

            kit_origin, _kit_seed, _ = _init_bare_with_commit(root, "kit", branch="master")
            kit_local = root / "mem_test_kit"
            subprocess.run(
                ["git", "clone", "-b", "master", str(kit_origin), str(kit_local)],
                check=True,
                capture_output=True,
            )
            # Dirty tracked file must fail closed
            (kit_local / "README.md").write_text("dirty\n", encoding="utf-8")

            suite = load_suite_config(MINI8_DIR / "daily_suite.yml")
            res = update_repositories(
                suite=suite,
                reports_root=reports_root,
                apply=True,
                update_kit=True,
                update_sut=False,
                update_competitors=False,
                kit_dir=kit_local,
                work_dir=work_dir,
                env={},
            )
            self.assertFalse(res["ok"])
            self.assertTrue(any("uncommitted tracked changes" in e for e in res["errors"]))

            # Active .daily-suite.lock must block apply
            lock_path = reports_root / ".daily-suite.lock"
            with lock_path.open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(SystemExit) as ctx:
                    update_repositories(
                        suite=suite,
                        reports_root=reports_root,
                        apply=True,
                        update_kit=False,
                        update_sut=False,
                        update_competitors=False,
                        kit_dir=kit_local,
                        work_dir=work_dir,
                        env={},
                    )
                self.assertIn("already active", str(ctx.exception))

            # CLI `update --dry-run` works when --suite-config is omitted (uses default)
            rc = runner_main(
                [
                    "update",
                    "--dry-run",
                    "--skip-kit",
                    "--skip-sut",
                    "--skip-competitors",
                    "--reports-root",
                    str(reports_root),
                ]
            )
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
