"""Unit tests for isolated SUT repo/fork/branch/PR resolution and trend isolation."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mem_eval_workbench.daily import runner, sut_source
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


if __name__ == "__main__":
    unittest.main()
