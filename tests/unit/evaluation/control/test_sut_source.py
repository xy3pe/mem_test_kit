"""Unit tests for isolated SUT repo/fork/branch/MR resolution and trend isolation."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT / "local-mini8"), str(ROOT / "template")]

import daily_runner
from evaluation.control import sut_source


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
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
    (path / "jiuwen_memory" / "api" / "__init__.py").write_text("MARKER = 'base'\n", encoding="utf-8")
    dep_lines = ", ".join(f'"{d}"' for d in (deps or ["pyyaml>=6.0", "httpx>=0.28"]))
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "JiuwenMemory"\nversion = "0.1.0"\ndependencies = [{dep_lines}]\n',
        encoding="utf-8",
    )
    _git(path, "add", ".")
    _git(path, "commit", "-qm", f"init {branch}")
    return _git(path, "rev-parse", "HEAD")


class SutSourceValidationTests(unittest.TestCase):
    def test_valid_official_fork_tree_and_mr_inputs(self):
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "https://gitcode.com/openJiuwen/agent-memory", "ref": "mem2.0"}
            ),
            {"repo_url": "https://gitcode.com/openJiuwen/agent-memory.git", "ref": "mem2.0"},
        )
        # Fork repo + branch
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "https://gitcode.com/alice/agent-memory.git", "ref": "feat/my-recall"}
            ),
            {"repo_url": "https://gitcode.com/alice/agent-memory.git", "ref": "feat/my-recall"},
        )
        # Browser /tree/<branch> pasted into repo_url
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "https://gitcode.com/alice/agent-memory/tree/feat/my-recall", "ref": ""}
            ),
            {"repo_url": "https://gitcode.com/alice/agent-memory.git", "ref": "feat/my-recall"},
        )
        # Browser /pull/<id> pasted into ref field
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "", "ref": "https://gitcode.com/openJiuwen/agent-memory/pull/559"}
            ),
            {"repo_url": "https://gitcode.com/openJiuwen/agent-memory.git", "ref": "PR#559"},
        )
        # Browser /merge_requests/<id>
        self.assertEqual(
            sut_source.normalize_sut_source(
                {"repo_url": "", "ref": "https://gitcode.com/alice/agent-memory/merge_requests/42"}
            ),
            {"repo_url": "https://gitcode.com/alice/agent-memory.git", "ref": "PR#42"},
        )
        # Shorthand MR / PR inputs normalize display_ref to PR#<id> while preserving host fetch_ref
        self.assertEqual(sut_source.normalize_ref("!559"), ("PR#559", "refs/merge-requests/559/head"))
        self.assertEqual(sut_source.normalize_ref("mr#559"), ("PR#559", "refs/merge-requests/559/head"))
        self.assertEqual(sut_source.normalize_ref("PR#559", host="gitcode.com"), ("PR#559", "refs/merge-requests/559/head"))
        self.assertEqual(
            sut_source.normalize_ref("PR#12", host="github.com"),
            ("PR#12", "refs/pull/12/head"),
        )
        # Official main detection
        self.assertTrue(
            sut_source.is_official_default_source(sut_source.OFFICIAL_SUT_REPO, "mem2.0")
        )
        self.assertFalse(
            sut_source.is_official_default_source("https://gitcode.com/alice/agent-memory.git", "mem2.0")
        )
        self.assertFalse(
            sut_source.is_official_default_source(sut_source.OFFICIAL_SUT_REPO, "PR#559")
        )

    def test_rejects_unsafe_urls_and_refs(self):
        bad_urls = [
            "file:///etc/passwd",
            "http://gitcode.com/openJiuwen/agent-memory.git",
            "ssh://git@gitcode.com/openJiuwen/agent-memory.git",
            "ext::sh -c id",
            "https://user:pass@gitcode.com/openJiuwen/agent-memory.git",
            "https://evil.example.com/openJiuwen/agent-memory.git",
            "https://gitcode.com/openJiuwen/agent-memory.git?foo=1",
            "--upload-pack=id",
            "/tmp/local-repo",  # Rejected when allow_local=False
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    sut_source.normalize_repo_url(url)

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
            with self.subTest(ref=ref):
                with self.assertRaises(ValueError):
                    sut_source.normalize_ref(ref)


class SutSourceIsolationTests(unittest.TestCase):
    def test_isolated_fork_branch_mr_and_dep_drift_without_mutating_shared_sut(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            shared_sut = bench / "env" / "sut"
            base_commit = _init_sut_repo(shared_sut, branch="mem2.0")

            # Create a separate fork working repo with a custom branch and an MR ref.
            fork_work = root / "fork-work"
            _init_sut_repo(fork_work, branch="mem2.0")
            _git(fork_work, "checkout", "-qb", "feat/fork-recall")
            (fork_work / "jiuwen_memory" / "api" / "__init__.py").write_text(
                "MARKER = 'fork-branch'\n", encoding="utf-8"
            )
            _git(fork_work, "commit", "-qam", "fork recall tweak")
            fork_branch_sha = _git(fork_work, "rev-parse", "HEAD")

            # Also create a separate MR commit with changed pyproject deps + MR#559 ref in bare fork.
            _git(fork_work, "checkout", "-qb", "mr-559-src")
            (fork_work / "pyproject.toml").write_text(
                '[project]\nname = "JiuwenMemory"\nversion = "0.1.0"\ndependencies = ["pyyaml>=6.0", "numpy>=2.0"]\n',
                encoding="utf-8",
            )
            _git(fork_work, "commit", "-qam", "add numpy dep")
            mr_sha = _git(fork_work, "rev-parse", "HEAD")

            fork_bare = root / "fork-bare.git"
            subprocess.run(["git", "clone", "--bare", "-q", str(fork_work), str(fork_bare)], check=True)
            _git(fork_bare, "update-ref", "refs/merge-requests/559/head", mr_sha)
            # Create an annotated tag pointing to fork_branch_sha to test peeled commit SHA resolution.
            _git(fork_work, "checkout", "-q", "feat/fork-recall")
            _git(fork_work, "tag", "-a", "v9.9-ann", "-m", "annotated release")
            _git(fork_work, "push", "-q", str(fork_bare), "refs/tags/v9.9-ann")

            # 1) Fast ls-remote preview (downloads zero checkouts) + annotated tag peels to commit SHA!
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

            # 2) Materialize fork branch into isolated immutable checkout.
            res_branch = sut_source.resolve_sut_source(
                bench,
                str(fork_bare),
                "feat/fork-recall",
                allow_local=True,
                materialize=True,
                base_sut=shared_sut,
            )
            co_branch = Path(res_branch["checkout_dir"])
            self.assertEqual(res_branch["commit"], fork_branch_sha)
            self.assertIn("fork-branch", (co_branch / "jiuwen_memory/api/__init__.py").read_text())
            self.assertFalse(res_branch["deps_changed"])
            self.assertFalse(res_branch["is_official_main"])

            # 3) Materialize PR#559 via legacy !559 shorthand (detects pyproject dependency drift!).
            res_mr = sut_source.resolve_sut_source(
                bench,
                str(fork_bare),
                "!559",
                allow_local=True,
                materialize=True,
                base_sut=shared_sut,
            )
            self.assertEqual(res_mr["commit"], mr_sha)
            self.assertEqual(res_mr["ref"], "PR#559")
            self.assertEqual(res_mr["sut_mr"], "559")
            self.assertTrue(res_mr["deps_changed"])
            self.assertIn("pyproject.toml", res_mr["deps_warning"])

            # 4) Materialize by short SHA works too.
            res_sha = sut_source.resolve_sut_source(
                bench,
                str(fork_bare),
                fork_branch_sha[:10],
                allow_local=True,
                materialize=True,
                base_sut=shared_sut,
            )
            self.assertEqual(res_sha["commit"], fork_branch_sha)
            self.assertEqual(res_sha["checkout_dir"], str(co_branch))

            # 5) Shared <bench>/env/sut was NEVER touched!
            self.assertEqual(_git(shared_sut, "rev-parse", "HEAD"), base_commit)
            self.assertIn("base", (shared_sut / "jiuwen_memory/api/__init__.py").read_text())


class TrendIsolationTests(unittest.TestCase):
    def _write_report(
        self,
        run_dir: Path,
        *,
        run_date: str,
        score: float,
        repository: str,
        ref: str = "",
        is_custom: bool = False,
    ) -> None:
        run_dir.mkdir(parents=True, exist_ok=True)
        doc = {
            "schema_version": 1,
            "generated_at": f"{run_date}T08:00:00+08:00",
            "1_test_subject": {
                "subject_id": "agent_memory",
                "subject_name": "Agent Memory",
                "subject_type": "agent_memory",
                "repository": repository,
                "sut_repo": repository,
                "ref": ref,
                "is_custom_branch": is_custom,
                "is_official_main": not is_custom,
                "commit": "abc123456789",
                "run_date": run_date,
                "started_at": f"{run_date}T00:00:00+08:00",
                "selection": {"selection_key": "daily-422"},
            },
            "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
            "3_question_results_and_accuracy": {
                "overall_accuracy": {
                    "planned_questions": 10,
                    "succeeded_questions": 10,
                    "overall_mean_score_percent": score,
                    "binary_accuracy_percent": score,
                }
            },
            "4_question_token_usage_by_stage": {
                "totals_by_stage": {"all_llm": {"total_tokens": 100}, "all_embedding": {"total_tokens": 50}}
            },
            "6_cache_hit_rate_stats": {
                "llm_cache": {"hit_rate_percent": 50.0},
                "embedding_cache": {"item_hit_rate_percent": 90.0},
            },
        }
        (run_dir / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_fork_branch_run_excluded_from_primary_trend(self):
        with TemporaryDirectory() as tmp:
            reports = Path(tmp)
            self._write_report(
                reports / "2026-12-03_00-00-01" / "agent_memory__baseline_top50",
                run_date="2026-12-03",
                score=88.5,
                repository=sut_source.OFFICIAL_SUT_REPO,
                ref="mem2.0",
                is_custom=False,
            )
            self._write_report(
                reports / "2026-12-03_14-00-00" / "agent_memory__baseline_top50",
                run_date="2026-12-03",
                score=72.0,
                repository="https://gitcode.com/alice/agent-memory.git",
                ref="feat/experimental",
                is_custom=True,
            )
            trend = daily_runner.build_daily_trend(reports)
            self.assertEqual(trend["primary_report_count"], 1)
            self.assertEqual(trend["primary_rows"][0]["overall_mean_score_percent"], 88.5)
            self.assertEqual(trend["archived_report_count"], 1)
            self.assertIn("自定义分支/Fork", trend["archived_rows"][0]["archive_reason"])
            self.assertFalse(trend["archived_rows"][0]["is_official_main"])

    def test_fallback_official_check_handles_fork_repository_and_non_mem2_ref(self):
        self.assertFalse(
            sut_source.is_report_official_main(
                {
                    "subject_id": "agent_memory",
                    "subject_type": "agent_memory",
                    "repository": "https://gitcode.com/alice/agent-memory.git",
                }
            )
        )
        self.assertFalse(
            sut_source.is_report_official_main(
                {
                    "subject_id": "agent_memory",
                    "subject_type": "agent_memory",
                    "repository": sut_source.OFFICIAL_SUT_REPO,
                    "ref": "feat/experimental",
                }
            )
        )
        self.assertTrue(
            sut_source.is_report_official_main(
                {
                    "subject_id": "agent_memory",
                    "subject_type": "agent_memory",
                    "repository": sut_source.OFFICIAL_SUT_REPO,
                    "ref": "mem2.0",
                }
            )
        )

    def test_closed_loop_run_spec_collect_build_report_and_trend_isolation(self):
        from daily_report import generate_report_for_run

        with TemporaryDirectory() as tmp:
            reports = Path(tmp)
            fork_run = reports / "2026-12-03_15-00-00" / "agent_memory__baseline_top50"
            (fork_run / "artifacts/canonical/histories").mkdir(parents=True)
            (fork_run / "artifacts/canonical/queries").mkdir(parents=True)
            (fork_run / "mini8-run.json").write_text(
                json.dumps({"run_id": "daily-fork-1", "method_fingerprint": "fp", "deployment_id": "dep"}),
                encoding="utf-8",
            )
            (fork_run / "run-spec.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "target_id": "agent_memory__baseline_top50",
                        "run_date": "2026-12-03",
                        "run_id": "daily-fork-1",
                        "subject": {
                            "subject_id": "agent_memory",
                            "subject_name": "Agent Memory",
                            "subject_type": "agent_memory",
                            "repository": "https://gitcode.com/alice/agent-memory.git",
                            "sut_repo": "https://gitcode.com/alice/agent-memory.git",
                            "ref": "MR#559",
                            "sut_mr": "559",
                            "is_custom_branch": True,
                            "is_official_main": False,
                            "commit": "abc123456789",
                            "kit_commit": "def987654321",
                        },
                        "config_group": {
                            "name": "baseline_top50",
                            "description": "baseline",
                            "cutoffs": [50],
                            "primary_cutoff": 50,
                            "llm": {"model": "DeepSeek-V4.1-Flash-1017"},
                            "embedding": {"model": "BAAI/bge-m3"},
                            "cache_policy": {"llm_cache_mode": "read-write", "embedding_cache_mode": "read-write"},
                        },
                        "selection": {"selection_key": "daily-422", "selection_digest": "d" * 64},
                    }
                ),
                encoding="utf-8",
            )
            report, paths = generate_report_for_run(fork_run, subject_type="agent_memory")
            s1 = report["1_test_subject"]
            self.assertEqual(s1["sut_repo"], "https://gitcode.com/alice/agent-memory.git")
            self.assertEqual(s1["ref"], "MR#559")
            self.assertEqual(s1["sut_mr"], "559")
            self.assertTrue(s1["is_custom_branch"])
            self.assertFalse(s1["is_official_main"])
            self.assertIn("MR#559", Path(paths["html_path"]).read_text(encoding="utf-8"))
            self.assertIn("MR#559", Path(paths["markdown_path"]).read_text(encoding="utf-8"))

            # Official run on same day + our generated fork report -> fork MUST stay out of primary_rows!
            self._write_report(
                reports / "2026-12-03_00-00-01" / "agent_memory__baseline_top50",
                run_date="2026-12-03",
                score=86.0,
                repository=sut_source.OFFICIAL_SUT_REPO,
                ref="mem2.0",
                is_custom=False,
            )
            trend = daily_runner.build_daily_trend(reports)
            self.assertEqual(trend["primary_report_count"], 1)
            self.assertEqual(trend["primary_rows"][0]["overall_mean_score_percent"], 86.0)
            self.assertEqual(trend["archived_report_count"], 1)
            self.assertFalse(trend["archived_rows"][0]["is_official_main"])
            self.assertEqual(trend["archived_rows"][0]["sut_mr"], "559")

    def test_latest_official_main_revision_tracks_official_head_only(self):
        with TemporaryDirectory() as tmp:
            bench = Path(tmp)
            # Without recorded head -> falls back cleanly
            rev, tags = sut_source.latest_official_main_revision(bench, "a" * 40, ["v1.0"])
            self.assertEqual(rev, "a" * 40)
            self.assertEqual(tags, ["v1.0"])

            # Recording official mem2.0 head updates returned revision
            new_sha = "1234567890abcdef1234567890abcdef12345678"
            sut_source._record_official_main_head(bench, new_sha)
            rev2, tags2 = sut_source.latest_official_main_revision(bench, "a" * 40, ["v1.0"])
            self.assertEqual(rev2, new_sha)
            self.assertEqual(tags2, [])


if __name__ == "__main__":
    unittest.main()
