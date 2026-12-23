"""Unit tests for isolated SUT repo/fork/branch/PR resolution and trend isolation."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mem_eval_workbench.daily import runner, sut_source, sut_source_git, updater_git
from mem_eval_workbench.reporting import daily_report


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sut_repo(path: Path, *, branch: str = "mem2.0", deps: list[str] | None = None) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
    (path / "jiuwen_memory" / "api").mkdir(parents=True, exist_ok=True)
    (path / "jiuwen_memory" / "__init__.py").write_text("__version__ = '0.1'\n", encoding="utf-8")
    (path / "jiuwen_memory" / "api" / "__init__.py").write_text(
        "MARKER = 'base'\n", encoding="utf-8"
    )
    dep_lines = ", ".join(f'"{d}"' for d in (deps or ["pyyaml>=6.0", "httpx>=0.28"]))
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "JiuwenMemory"\nversion = "0.1.0"\ndependencies = [{dep_lines}]\n',
        encoding="utf-8",
    )
    _git(path, "add", ".")
    _git(path, "commit", "-qm", f"init {branch}")
    return _git(path, "rev-parse", "HEAD")


class SutSourceValidationTests(unittest.TestCase):
    """Tests for URL/ref validation, PR parsing, and fail-closed security rules."""

    def test_valid_official_fork_tree_and_pr_inputs(self) -> None:
        self.assertEqual(sut_source.EMPTY_SUT_SOURCE, {"repo_url": "", "ref": ""})
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "https://gitcode.com/openJiuwen/agent-memory", "ref": "mem2.0"}
            ),
            {"repo_url": "https://gitcode.com/openJiuwen/agent-memory.git", "ref": "mem2.0"},
        )
        self.assertEqual(
            sut_source.normalize_sut_source(
                {
                    "repo_url": "https://gitcode.com/alice/agent-memory/tree/feat/my-recall",
                    "ref": "",
                }
            ),
            {"repo_url": "https://gitcode.com/alice/agent-memory.git", "ref": "feat/my-recall"},
        )
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "", "ref": "https://gitcode.com/openJiuwen/agent-memory/pull/559"}
            ),
            {"repo_url": "https://gitcode.com/openJiuwen/agent-memory.git", "ref": "PR#559"},
        )
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "", "ref": "https://gitcode.com/alice/agent-memory/merge_requests/42"}
            ),
            {"repo_url": "https://gitcode.com/alice/agent-memory.git", "ref": "PR#42"},
        )
        self.assertEqual(
            sut_source.parse_pr_reference("!559"),
            ("559", "PR#559", "refs/merge-requests/559/head"),
        )
        self.assertEqual(
            sut_source.parse_pr_reference("PR#12", host="github.com"),
            ("12", "PR#12", "refs/pull/12/head"),
        )
        self.assertEqual(
            sut_source.normalize_ref("!559"), ("PR#559", "refs/merge-requests/559/head")
        )
        self.assertTrue(
            sut_source.is_official_default_source(sut_source.OFFICIAL_SUT_REPO, "mem2.0")
        )
        self.assertFalse(
            sut_source.is_official_default_source(
                "https://gitcode.com/alice/agent-memory.git", "mem2.0"
            )
        )

    def test_rejects_unsafe_urls_and_refs(self) -> None:
        bad_urls = [
            "file:///etc/passwd",
            "http://gitcode.com/openJiuwen/agent-memory.git",
            "ssh://git@gitcode.com/openJiuwen/agent-memory.git",
            "ext::sh -c id",
            "https://user:pass@gitcode.com/openJiuwen/agent-memory.git",
            "https://evil.example.com/openJiuwen/agent-memory.git",
            "https://gitcode.com/openJiuwen/agent-memory.git?foo=1",
            "--upload-pack=id",
            "/tmp/local-repo",
        ]
        for url in bad_urls:
            with self.subTest(url=url), self.assertRaises(sut_source.SUTSourceError):
                sut_source.validate_repo_url(url)

        bad_refs = [
            "-bad-option",
            "--all",
            "feat..main",
            "branch@{0}",
            "refs/notes/foo",
            "bad branch",
            "branch.lock",
        ]
        for ref in bad_refs:
            with self.subTest(ref=ref), self.assertRaises(sut_source.SUTSourceError):
                sut_source.normalize_ref(ref)


class MirrorFetchTests(unittest.TestCase):
    """Exercise Git's actual local upload-pack negotiation without accessing a network."""

    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote = self.root / "upstream"
        self.first = _init_sut_repo(self.remote, branch="master")
        self.mirror = self.root / "mirror.git"
        sut_source_git.ensure_mirror(self.mirror)

    def fetch(self, ref: str) -> str:
        return sut_source_git.fetch_commit_into_mirror(
            self.mirror, str(self.remote), ref, allow_file_protocol=True, timeout=10
        )

    def test_next_fetch_advertises_the_previous_commit_without_fetch_head(self) -> None:
        self.assertEqual(self.fetch("master"), self.first)
        (self.mirror / "FETCH_HEAD").write_text("", encoding="utf-8")
        _git(self.remote, "commit", "--allow-empty", "-qm", "next")
        second = _git(self.remote, "rev-parse", "HEAD")
        trace = self.root / "packets.log"
        with patch.dict(os.environ, {"GIT_TRACE_PACKET": str(trace)}):
            self.assertEqual(self.fetch("master"), second)
        self.assertIn(f"have {self.first}", trace.read_text(encoding="utf-8"))
        self.assertEqual(_git(self.mirror, "for-each-ref", "--format=%(objectname)"), second)

    def test_previous_branch_name_does_not_block_a_nested_branch(self) -> None:
        _git(self.remote, "branch", "feature")
        self.assertEqual(self.fetch("feature"), self.first)
        _git(self.remote, "branch", "-m", "feature", "retired")
        _git(self.remote, "checkout", "-qb", "feature/topic")
        _git(self.remote, "commit", "--allow-empty", "-qm", "topic")
        topic = _git(self.remote, "rev-parse", "HEAD")
        self.assertEqual(self.fetch("feature/topic"), topic)
        tips = _git(self.mirror, "for-each-ref", "--format=%(objectname)").splitlines()
        self.assertCountEqual(tips, [self.first, topic])

    def test_branch_rewind_and_deletion_do_not_reuse_a_stale_tip(self) -> None:
        _git(self.remote, "checkout", "-qb", "feature/topic")
        _git(self.remote, "commit", "--allow-empty", "-qm", "topic")
        topic = _git(self.remote, "rev-parse", "HEAD")
        self.assertEqual(self.fetch("refs/heads/feature/topic"), topic)
        _git(self.remote, "checkout", "-q", "master")
        _git(self.remote, "branch", "-f", "feature/topic", self.first)
        self.assertEqual(self.fetch("feature/topic"), self.first)
        self.assertEqual(_git(self.mirror, "for-each-ref", "--format=%(objectname)"), self.first)
        _git(self.remote, "branch", "-m", "feature/topic", "retired")
        with self.assertRaises(sut_source_git.SUTSourceError):
            self.fetch("feature/topic")

    def test_head_tag_pr_fallback_and_sha_resolve_the_requested_commit(self) -> None:
        _git(self.remote, "tag", "-a", "v1", "-m", "release")
        _git(self.remote, "commit", "--allow-empty", "-qm", "next")
        second = _git(self.remote, "rev-parse", "HEAD")
        _git(self.remote, "update-ref", "refs/pull/7/head", second)
        self.assertEqual(self.fetch("HEAD"), second)
        self.assertEqual(_git(self.mirror, "for-each-ref", "--format=%(objectname)"), second)
        self.assertEqual(self.fetch("v1"), self.first)
        self.assertEqual(self.fetch("refs/tags/v1"), self.first)
        self.assertEqual(self.fetch("refs/merge-requests/7/head"), second)
        self.assertEqual(self.fetch(self.first), self.first)
        self.assertEqual(self.fetch(second[:10]), second)


class SutSourceIsolationTests(unittest.TestCase):
    """Tests for isolated fork/branch/PR mirror checkouts without mutating shared SUT."""

    def test_isolated_fork_branch_mr_and_dep_drift_without_mutating_shared_sut(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            shared_sut = bench / "env" / "sut"
            base_commit = _init_sut_repo(shared_sut, branch="mem2.0")

            fork_work = root / "fork-work"
            _init_sut_repo(fork_work, branch="mem2.0")
            _git(fork_work, "checkout", "-qb", "feat/fork-recall")
            (fork_work / "jiuwen_memory" / "api" / "__init__.py").write_text(
                "MARKER = 'fork-branch'\n", encoding="utf-8"
            )
            _git(fork_work, "commit", "-qam", "fork recall tweak")
            fork_branch_sha = _git(fork_work, "rev-parse", "HEAD")

            _git(fork_work, "checkout", "-qb", "mr-559-src")
            (fork_work / "pyproject.toml").write_text(
                '[project]\nname = "JiuwenMemory"\nversion = "0.1.0"\n'
                'dependencies = ["pyyaml>=6.0", "numpy>=2.0"]\n',
                encoding="utf-8",
            )
            _git(fork_work, "commit", "-qam", "add numpy dep")
            mr_sha = _git(fork_work, "rev-parse", "HEAD")

            fork_bare = root / "fork-bare.git"
            subprocess.run(
                ["git", "clone", "--bare", "-q", str(fork_work), str(fork_bare)], check=True
            )
            _git(fork_bare, "update-ref", "refs/merge-requests/559/head", mr_sha)
            _git(fork_work, "checkout", "-q", "feat/fork-recall")
            _git(fork_work, "tag", "-a", "v9.9-ann", "-m", "annotated release")
            _git(fork_work, "push", "-q", str(fork_bare), "refs/tags/v9.9-ann")

            preview = sut_source.resolve_sut_source(
                bench,
                str(fork_bare),
                "feat/fork-recall",
                allow_local=True,
                materialize=False,
                fast_ls_remote=True,
            )
            self.assertEqual(preview["commit"], fork_branch_sha)
            self.assertEqual(preview["checkout_dir"], "")
            self.assertFalse(preview["is_official_main"])
            self.assertFalse((bench / "env" / "sut-checkouts").exists())

            tag_preview = sut_source.resolve_sut_source(
                bench,
                str(fork_bare),
                "v9.9-ann",
                allow_local=True,
                materialize=False,
                fast_ls_remote=True,
            )
            self.assertEqual(tag_preview["commit"], fork_branch_sha)

            res_branch = sut_source.prepare_sut_checkout(
                bench,
                str(fork_bare),
                "feat/fork-recall",
                allow_local=True,
                base_sut=shared_sut,
            )
            co_branch = Path(res_branch["checkout_dir"])
            self.assertEqual(res_branch["commit"], fork_branch_sha)
            self.assertIn(
                "fork-branch", (co_branch / "jiuwen_memory/api/__init__.py").read_text("utf-8")
            )
            self.assertFalse(res_branch["deps_changed"])

            res_mr = sut_source.prepare_sut_checkout(
                bench,
                str(fork_bare),
                "!559",
                allow_local=True,
                base_sut=shared_sut,
            )
            self.assertEqual(res_mr["commit"], mr_sha)
            self.assertEqual(res_mr["ref"], "PR#559")
            self.assertEqual(res_mr["sut_mr"], "559")
            self.assertTrue(res_mr["deps_changed"])
            self.assertIn("pyproject.toml", res_mr["deps_warning"])

            res_sha = sut_source.prepare_sut_checkout(
                bench,
                str(fork_bare),
                fork_branch_sha[:10],
                allow_local=True,
                base_sut=shared_sut,
            )
            self.assertEqual(res_sha["commit"], fork_branch_sha)
            self.assertEqual(res_sha["checkout_dir"], str(co_branch))

            self.assertEqual(_git(shared_sut, "rev-parse", "HEAD"), base_commit)
            self.assertIn("base", (shared_sut / "jiuwen_memory/api/__init__.py").read_text("utf-8"))


class TrendIsolationTests(unittest.TestCase):
    """Verify custom branch/fork/PR runs are isolated from official main trend charts."""

    @staticmethod
    def _write_report(run_dir: Path, meta: dict[str, object]) -> None:
        run_dir.mkdir(parents=True, exist_ok=True)
        doc = {
            "schema_version": 1,
            "run_date": meta["run_date"],
            "generated_at": f"{meta['run_date']}T12:00:00+08:00",
            "1_test_subject": {
                "subject_id": "agent_memory",
                "subject_name": "Agent Memory",
                "subject_type": "agent_memory",
                "repository": meta["repository"],
                "commit": "abcdef123456",
                "ref": meta.get("ref", ""),
                "run_date": meta["run_date"],
                "is_custom_branch": bool(meta.get("is_custom", False)),
                "selection": {"selection_key": "daily-v2"},
            },
            "2_config_group": {
                "config_group": "baseline_top50",
                "primary_cutoff": 50,
                "cutoffs": [50],
                "selection_key": "daily-v2",
            },
            "3_question_results_and_accuracy": {
                "primary_cutoff": 50,
                "overall_accuracy": {
                    "planned_questions": 100,
                    "completed_questions": 100,
                    "succeeded_questions": 100,
                    "overall_mean_score_percent": meta["score"],
                },
                "by_source": {},
                "questions": [],
            },
            "4_question_token_usage_by_stage": {
                "totals_by_stage": {"all_llm": {"total_tokens": 100}}
            },
            "5_question_duration_by_stage": {"overall": {"total_seconds": 10.0}},
            "6_cache_hit_rate_stats": {
                "llm_cache": {"hit_rate_percent": 50.0},
                "embedding_cache": {"item_hit_rate_percent": 50.0},
            },
        }
        (run_dir / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_custom_branch_runs_excluded_from_official_trend(self) -> None:
        with TemporaryDirectory() as tmp:
            reports_root = Path(tmp) / "reports"
            self._write_report(
                reports_root / "2026-11-28" / "agent_memory__baseline_top50",
                {
                    "run_date": "2026-11-28",
                    "score": 81.0,
                    "repository": sut_source.OFFICIAL_SUT_REPO,
                    "ref": "mem2.0",
                },
            )
            self._write_report(
                reports_root / "2026-11-29" / "agent_memory__baseline_top50__exp1",
                {
                    "run_date": "2026-11-29",
                    "score": 95.0,
                    "repository": "https://gitcode.com/alice/agent-memory.git",
                    "ref": "feat/experimental",
                    "is_custom": True,
                },
            )
            self._write_report(
                reports_root / "2026-11-30" / "agent_memory__baseline_top50",
                {
                    "run_date": "2026-11-30",
                    "score": 83.0,
                    "repository": sut_source.OFFICIAL_SUT_REPO,
                    "ref": "mem2.0",
                },
            )
            trend = runner.build_daily_trend(reports_root)
            self.assertEqual(len(trend["primary_rows"]), 2)
            custom_archived = [r for r in trend["archived_rows"] if r.get("is_custom_branch")]
            self.assertEqual(len(custom_archived), 1)
            self.assertEqual(custom_archived[0]["sut_ref"], "feat/experimental")

            # Verify generate_report_for_run handles custom run_spec fields cleanly
            custom_dir = reports_root / "2026-11-30" / "custom_report_check"
            custom_dir.mkdir(parents=True)
            (custom_dir / "run-spec.json").write_text(
                json.dumps(
                    {
                        "run_date": "2026-11-30",
                        "subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "subject_type": "agent_memory",
                            "repository": "https://gitcode.com/alice/agent-memory.git",
                            "commit": "1234567890ab",
                            "ref": "PR#559",
                            "is_custom_branch": True,
                        },
                        "config_group": {
                            "name": "baseline_top50",
                            "cutoffs": [50],
                            "primary_cutoff": 50,
                        },
                    }
                ),
                encoding="utf-8",
            )
            doc, _ = daily_report.generate_report_for_run(custom_dir)
            self.assertTrue(doc["1_test_subject"]["is_custom_branch"])
            self.assertEqual(doc["1_test_subject"]["ref"], "PR#559")


class SutSourceGitRetryTests(unittest.TestCase):
    """Tests for low-speed stall detection, bounded retries, and error diagnostics in run_git."""

    def test_remote_fetch_injects_low_speed_flags_and_retries_transient_error(self) -> None:
        repo_url = "https://github.com/xy3pe/mem_test_kit.git"
        calls: list[list[str]] = []
        sleeps: list[float] = []
        responses = [
            subprocess.CompletedProcess(
                ["git"],
                128,
                stdout="",
                stderr=(
                    "fatal: unable to access 'https://github.com/xy3pe/mem_test_kit.git/': "
                    "Operation too slow. Less than 1000 bytes/sec transferred the last 20 seconds"
                ),
            ),
            subprocess.CompletedProcess(["git"], 0, stdout="", stderr=""),
        ]

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return responses[len(calls) - 1]

        with (
            patch("mem_eval_workbench.daily.sut_source_git.subprocess.run", side_effect=fake_run),
            patch("mem_eval_workbench.daily.sut_source_git.time.sleep", side_effect=sleeps.append),
        ):
            proc = sut_source_git.run_git(
                ["--git-dir", "/tmp/m.git", "fetch", "--no-tags", "--", repo_url, "master"],
                repo_url=repo_url,
                timeout=120.0,
            )

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("http.connectTimeout=20", calls[0])
        self.assertIn("http.lowSpeedLimit=1000", calls[0])
        self.assertIn("http.lowSpeedTime=20", calls[0])
        self.assertNotIn("http.version=HTTP/1.1", calls[0])
        self.assertIn("http.version=HTTP/1.1", calls[1])
        self.assertEqual(sleeps, [1.0])

    def test_remote_fetch_retries_expected_flush_and_smart_http_truncations(self) -> None:
        repo_url = "https://github.com/xy3pe/mem_test_kit.git"
        calls: list[list[str]] = []
        sleeps: list[float] = []
        responses = [
            subprocess.CompletedProcess(
                ["git"], 128, stdout="", stderr="fatal: expected flush after ref listing"
            ),
            subprocess.CompletedProcess(
                ["git"], 128, stdout="", stderr="fatal: the remote end hung up unexpectedly"
            ),
            subprocess.CompletedProcess(
                ["git"],
                128,
                stdout="",
                stderr="error: RPC failed; HTTP 500 curl 56 Recv failure\nfatal: unexpected EOF",
            ),
            subprocess.CompletedProcess(["git"], 0, stdout="", stderr=""),
        ]

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return responses[len(calls) - 1]

        with (
            patch("mem_eval_workbench.daily.sut_source_git.subprocess.run", side_effect=fake_run),
            patch("mem_eval_workbench.daily.sut_source_git.time.sleep", side_effect=sleeps.append),
        ):
            proc = sut_source_git.run_git(
                ["--git-dir", "/tmp/m.git", "fetch", "--no-tags", "--", repo_url, "master"],
                repo_url=repo_url,
                timeout=120.0,
            )

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(calls), 4)
        self.assertNotIn("http.version=HTTP/1.1", calls[0])
        for retry_cmd in calls[1:]:
            self.assertIn("http.version=HTTP/1.1", retry_cmd)
        self.assertEqual(sleeps, [1.0, 3.0, 6.0])

    def test_remote_fetch_timeout_retries_four_times_with_fair_budget(self) -> None:
        repo_url = "https://github.com/xy3pe/mem_test_kit.git"
        calls: list[float] = []
        now = [1000.0]

        def fake_monotonic() -> float:
            return now[0]

        def fake_sleep(seconds: float) -> None:
            now[0] += seconds

        def fake_run(_cmd: list[str], **kwargs: object) -> None:
            timeout_val = kwargs["timeout"]
            assert isinstance(timeout_val, (int, float))
            calls.append(float(timeout_val))
            now[0] += float(timeout_val)
            raise subprocess.TimeoutExpired(["git"], float(timeout_val))

        with (
            patch("mem_eval_workbench.daily.sut_source_git.subprocess.run", side_effect=fake_run),
            patch(
                "mem_eval_workbench.daily.sut_source_git.time.monotonic", side_effect=fake_monotonic
            ),
            patch("mem_eval_workbench.daily.sut_source_git.time.sleep", side_effect=fake_sleep),
            self.assertRaises(sut_source_git.SUTSourceError) as ctx,
        ):
            sut_source_git.run_git(
                ["--git-dir", "/tmp/m.git", "fetch", "--no-tags", "--", repo_url, "master"],
                repo_url=repo_url,
                timeout=120.0,
            )

        self.assertEqual(len(calls), 4)
        self.assertLessEqual(calls[0], 30.0)
        self.assertIn("xy3pe/mem_test_kit", str(ctx.exception))
        self.assertIn(">120s", str(ctx.exception))

    def test_updater_git_fetch_retries_expected_flush_with_http1(self) -> None:
        seen_cmds: list[list[str]] = []
        responses = [
            subprocess.CompletedProcess(
                ["git"], 128, stdout="", stderr="fatal: expected flush after ref listing"
            ),
            subprocess.CompletedProcess(["git"], 0, stdout="", stderr=""),
        ]

        def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            return responses[len(seen_cmds) - 1]

        with patch("mem_eval_workbench.daily.updater_git.time.sleep"):
            # pylint: disable=protected-access
            proc = updater_git._git_fetch_with_retry(
                Path("/tmp/repo"), "origin", "master", run_cmd=fake_run
            )
            # pylint: enable=protected-access

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(seen_cmds), 2)
        self.assertNotIn("http.version=HTTP/1.1", seen_cmds[0])
        self.assertIn("http.version=HTTP/1.1", seen_cmds[1])

    def test_non_retryable_remote_error_fails_immediately_without_retry(self) -> None:
        repo_url = "https://github.com/xy3pe/mem_test_kit.git"
        calls = 0

        def fake_run(_cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(
                ["git"],
                128,
                stdout="",
                stderr=(
                    "remote: Repository not found.\n"
                    "fatal: repository 'https://github.com/xy3pe/mem_test_kit.git/' not found"
                ),
            )

        with (
            patch("mem_eval_workbench.daily.sut_source_git.subprocess.run", side_effect=fake_run),
            patch("mem_eval_workbench.daily.sut_source_git.time.sleep") as mock_sleep,
        ):
            proc = sut_source_git.run_git(
                ["ls-remote", "--", repo_url, "refs/heads/master"],
                repo_url=repo_url,
                timeout=20.0,
            )

        self.assertEqual(proc.returncode, 128)
        self.assertEqual(calls, 1)
        mock_sleep.assert_not_called()

    def test_fetch_commit_skips_fallback_ref_when_network_error_persists(self) -> None:
        repo_url = "https://github.com/xy3pe/mem_test_kit.git"
        failed = subprocess.CompletedProcess(
            ["git"],
            128,
            stdout="",
            stderr="fatal: unable to access 'https://github.com/xy3pe/mem_test_kit.git/': "
            "Failed to connect to github.com port 443: Connection timed out",
        )
        with (
            patch(
                "mem_eval_workbench.daily.sut_source_git.run_git", return_value=failed
            ) as mock_git,
            self.assertRaises(sut_source_git.SUTSourceError) as ctx,
        ):
            sut_source_git.fetch_commit_into_mirror(
                Path("/tmp/mirror.git"),
                repo_url,
                "master",
                allow_file_protocol=False,
                timeout=120.0,
            )

        self.assertEqual(mock_git.call_count, 1)
        self.assertIn("Connection timed out", str(ctx.exception))

    def test_local_git_call_skips_low_speed_flags_and_retries(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="Connection timed out")

        with patch("mem_eval_workbench.daily.sut_source_git.subprocess.run", side_effect=fake_run):
            proc = sut_source_git.run_git(["rev-parse", "HEAD"], timeout=10.0)

        self.assertEqual(proc.returncode, 128)
        self.assertEqual(len(seen_cmds), 1)
        self.assertFalse(any("lowSpeed" in part for part in seen_cmds[0]))


if __name__ == "__main__":
    unittest.main()
