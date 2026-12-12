"""Unit tests for deepseek_worker CLI parity, daily_query job validation, and seeds."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from mem_eval.common.contracts.dataset_types import DatasetScope
from mem_eval.engine.launcher.bootstrap import JobCommandContext, build_worker_command
from mem_eval.engine.launcher.manifest import CanonicalRunIdentity
from mem_eval.storage.evaluation_jobs import EvaluationJob
from mem_eval_workbench.daily import daily_query, deepseek_worker
from mem_eval_workbench.daily.competitors import score as competitor_score

run_target_mod = importlib.import_module("mem_eval_workbench.daily.run_target")


def test_worker_startup_skips_launcher_and_dataset_discovery() -> None:
    probe = """
import sys
import mem_eval_workbench.daily.deepseek_worker
unused = {"mem_eval.benchmark", "mem_eval.engine.launcher.bootstrap",
          "mem_eval.engine.launcher.launcher", "mem_eval.engine.launcher.query_recovery"}
if unused.intersection(sys.modules):
    raise RuntimeError(sorted(unused.intersection(sys.modules)))
"""
    subprocess.run([sys.executable, "-c", probe], check=True, timeout=60)


def _sample_history_payload() -> dict[str, object]:
    return {
        "schema_version": 2,
        "source_id": "longmemeval",
        "context_profile_id": "ctx-v1",
        "sample_id": 0,
        "runtime_scope": {"org": "eval:run-1:lme", "user": "u-1"},
        "queries": [{"query_id": "q-1", "answer_session_ids": ["s-1"]}],
        "history": {
            "history_id": "h-1",
            "dataset_id": "longmemeval",
            "source_version": "v1",
            "context_profile_id": "ctx-v1",
            "scope_org": "lme",
            "scope_user": "u-1",
            "metadata": {"question_type": "single-session-user"},
            "events": [
                {
                    "event_id": "ev-1",
                    "session_id": "s-1",
                    "turn_id": "t-1",
                    "role": "user",
                    "content": "I moved to Kyoto on 2024-03-10.",
                    "timestamp": "2024-03-10T08:30:00Z",
                    "metadata": {"speaker": "user", "infer": "true"},
                }
            ],
        },
    }


class DeepseekWorkerAndQueryTests(unittest.TestCase):
    """Regression coverage for C1 (worker CLI + job envelope + seeds) and M1 config fallbacks."""

    def test_build_worker_command_parses_cleanly_through_deepseek_worker(self) -> None:
        identity = CanonicalRunIdentity(
            run_id="run-123",
            attempt_id="1",
            method_fingerprint="fp-abc",
            deployment_id="dep-xyz",
        )
        env = {
            "CANONICAL_MEMORY_CONFIG": "/tmp/memory.yml",
            "CANONICAL_SUT_CONFIG": "/tmp/sut.yml",
            "CANONICAL_EVALUATOR_CONFIG": "/tmp/eval.yml",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            for kind, query_id, query_art in (
                ("history_build", "", None),
                ("query_eval", "q-1", Path("/tmp/query.json")),
            ):
                job = EvaluationJob(
                    job_id=f"{kind}-1",
                    run_id=identity.run_id,
                    kind=kind,
                    history_id="h-1",
                    query_id=query_id,
                    status="running",
                    payload_sha256="sha-1",
                    lease_owner="worker-1",
                    lease_token="tok-1",
                    lease_epoch=2,
                    lease_expires_at="2026-12-10T14:00:00+00:00",
                    created_at="2026-12-10T13:00:00+00:00",
                    updated_at="2026-12-10T13:00:00+00:00",
                )
                cmd = build_worker_command(
                    JobCommandContext(
                        job_worker_command=(
                            sys.executable,
                            "-B",
                            "-m",
                            "mem_eval_workbench.daily.deepseek_worker",
                        ),
                        job=job,
                        job_file=Path("/tmp/job.json"),
                        history_artifact_path=Path("/tmp/history.json"),
                        output_dir=Path("/tmp/out"),
                        artifact_root=Path("/tmp/artifacts"),
                        run_store_path=Path("/tmp/run_store.sqlite3"),
                        identity=identity,
                        query_artifact_path=query_art,
                        reuse_result_root="/tmp/reuse-root",
                        reuse_run_id="reuse-run-0",
                    )
                )
                argv = cmd[4:]
                parsed = deepseek_worker._parse_args(argv)  # pylint: disable=protected-access
                self.assertEqual(parsed.kind, kind)
                self.assertEqual(parsed.run_store, "/tmp/run_store.sqlite3")
                self.assertEqual(parsed.run_id, "run-123")
                self.assertEqual(parsed.method_fingerprint, "fp-abc")
                self.assertEqual(parsed.attempt, "2")
                self.assertEqual(parsed.reuse_result_root, "/tmp/reuse-root")
                self.assertEqual(parsed.reuse_run_id, "reuse-run-0")
                self.assertEqual(parsed.sut_config, "/tmp/sut.yml")
                self.assertEqual(parsed.evaluator_config, "/tmp/eval.yml")
                if kind == "query_eval":
                    self.assertEqual(parsed.query_artifact, "/tmp/query.json")

    def test_deepseek_worker_help_runs_offline(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "mem_eval_workbench.daily.deepseek_worker", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--run-store", proc.stdout)
        self.assertIn("--attempt", proc.stdout)
        self.assertIn("--reuse-result-root", proc.stdout)

    def test_validate_job_unwraps_launcher_envelope_and_accepts_flat_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            envelope = root / "envelope.json"
            envelope.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "job": {
                            "job_id": "q-job-1",
                            "kind": "query_eval",
                            "history_id": "h-1",
                            "query_id": "q-1",
                        },
                    }
                ),
                encoding="utf-8",
            )
            unwrapped = daily_query.validate_job(envelope, "query_eval")
            self.assertEqual(unwrapped["kind"], "query_eval")
            self.assertEqual(unwrapped["history_id"], "h-1")
            self.assertEqual(unwrapped["query_id"], "q-1")

            flat = root / "flat.json"
            flat.write_text(
                json.dumps({"kind": "history_build", "history_id": "h-1"}),
                encoding="utf-8",
            )
            parsed_flat = daily_query.validate_job(flat, "history_build")
            self.assertEqual(parsed_flat["kind"], "history_build")
            self.assertEqual(parsed_flat["history_id"], "h-1")

            with self.assertRaises(ValueError):
                daily_query.validate_job(envelope, "history_build")

            bad = root / "bad.json"
            bad.write_text(json.dumps({"schema_version": 1, "job": "invalid"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                daily_query.validate_job(bad, "query_eval")

    def test_seeds_from_history_preserves_boolean_infer_occurred_at_and_tags(self) -> None:
        payload = _sample_history_payload()
        scope = DatasetScope(org="eval:run-1:lme", user="u-1")

        with mock.patch.dict(os.environ, {"MINI8_INFER_ENABLED": "true"}, clear=False):
            seeds_false = deepseek_worker.seeds_from_history(payload, scope, infer=False)
        self.assertEqual(len(seeds_false), 1)
        seed = seeds_false[0]
        self.assertIs(seed.metadata["infer"], False)
        self.assertNotEqual(type(seed.metadata["infer"]), str)
        self.assertEqual(seed.occurred_at, datetime(2024, 3, 10, 8, 30, tzinfo=UTC))
        self.assertEqual(seed.tags, ["s-1"])
        self.assertEqual(seed.metadata["observation_date"], "2024-03-10")
        self.assertEqual(seed.answer_session_ids, ("s-1",))
        self.assertEqual(seed.question_type, "single-session-user")

        with mock.patch.dict(os.environ, {"MINI8_INFER_ENABLED": "false"}, clear=False):
            seeds_env_false = deepseek_worker.seeds_from_history(payload, scope, infer=True)
        self.assertIs(seeds_env_false[0].metadata["infer"], False)

    def test_daily_config_loaders_do_not_fallback_to_legacy_template_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_kit = Path(tmp)
            stale = fake_kit / "template" / "evaluation" / "configs" / "longmemeval_0804.yml"
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_text("memory_api: {}\n", encoding="utf-8")
            with (
                mock.patch.object(run_target_mod, "REPO_ROOT", fake_kit),
                self.assertRaises(FileNotFoundError),
            ):
                run_target_mod._load_base_memory_config(fake_kit)  # pylint: disable=protected-access
            with (
                mock.patch.object(competitor_score, "REPO_ROOT", fake_kit),
                self.assertRaises(FileNotFoundError),
            ):
                competitor_score._build_memory_payload(  # pylint: disable=protected-access
                    mock.MagicMock(), None
                )

    def test_query_job_imports_disclosure_level_from_retrieval_types(self) -> None:
        """query_job must import DisclosureLevel from retrieval.types, not common.type_def."""
        fake_pkg = types.ModuleType("jiuwen_memory")
        fake_common = types.ModuleType("jiuwen_memory.common")
        fake_type_def = types.ModuleType("jiuwen_memory.common.type_def")
        fake_retrieval = types.ModuleType("jiuwen_memory.retrieval")
        fake_retrieval_types = types.ModuleType("jiuwen_memory.retrieval.types")

        class _FakeContext:
            def __init__(self, **kwargs: object) -> None:
                self.kwargs = kwargs

        class _FakeDisclosureLevel:
            L0 = "L0"
            L2 = "L2"

        fake_type_def.Context = _FakeContext  # type: ignore[attr-defined]
        fake_retrieval_types.DisclosureLevel = _FakeDisclosureLevel  # type: ignore[attr-defined]
        fake_modules = {
            "jiuwen_memory": fake_pkg,
            "jiuwen_memory.common": fake_common,
            "jiuwen_memory.common.type_def": fake_type_def,
            "jiuwen_memory.retrieval": fake_retrieval,
            "jiuwen_memory.retrieval.types": fake_retrieval_types,
        }

        class _SentinelError(RuntimeError):
            pass

        with (
            mock.patch.dict(sys.modules, fake_modules, clear=False),
            mock.patch.object(daily_query, "configured_cutoffs", side_effect=_SentinelError("ok")),
            self.assertRaises(_SentinelError),
        ):
            daily_query.query_job(mock.MagicMock())


if __name__ == "__main__":
    unittest.main()
