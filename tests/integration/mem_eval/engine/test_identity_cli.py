"""Integration tests for the release identity CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
HASH = "a" * 64
SAMPLE_HASH = "b" * 64

_METHOD_SOURCES: tuple[str, ...] = (
    "configs/suites/longmemeval_0804.yml",
    "mem_eval/metrics/mem0_longmemeval_prompt.py",
    "mem_eval/common/contracts/benchmark.py",
    "mem_eval/common/contracts/qa_prompt_profiles.py",
    "mem_eval/common/contracts/task_protocol.py",
    "mem_eval/model_access/task_protocols.py",
    "mem_eval/model_access/task_protocol_runner.py",
    "mem_eval/model_access/dataset_protocols/longmemeval.py",
    "mem_eval/model_access/dataset_protocols/locomo_refined.py",
    "mem_eval/model_access/dataset_protocols/personamem.py",
    "mem_eval/model_access/dataset_protocols/beam.py",
    "mem_eval/model_access/dataset_protocols/qa_prompt_profiles.py",
    "mem_eval/model_access/dataset_protocols/registry.py",
    "jiuwen_memory/construction/extractor_impl/llm_extractor.py",
    "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py",
)

_MINIMAL_METHOD_CONFIG = (
    "globals:\n"
    "  chunk_size: 1024\n"
    "  construction_llm_max_attempts: 4\n"
    "  qa_llm_max_attempts: 6\n"
    "  empty_output_max_attempts: 2\n"
    "  embedding_max_attempts: 4\n"
)


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Phase One",
            "-c",
            "user.email=phase1@example.invalid",
            *args,
        ],
        cwd=root,
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()


def _write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class IdentityCliIntegrationTests(unittest.TestCase):
    """Verify build, verify, fields, dirty worktree rejection, and tamper detection."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.kit = base / "kit"
        self.deployment = base / "deployment"
        self.kit.mkdir()
        self.deployment.mkdir()

        contract = ROOT / "configs/deployment_contract.json"
        sources_text = "\n".join(_METHOD_SOURCES) + "\n"
        _write_file(
            self.kit / "configs/deployment_contract.json",
            contract.read_text(encoding="utf-8"),
        )
        _write_file(self.kit / "configs/suites/method_sources.txt", sources_text)
        _write_file(self.kit / "configs/suites/longmemeval_0804.yml", _MINIMAL_METHOD_CONFIG)
        _git(self.kit, "init", "-q")
        _git(self.kit, "add", ".")
        _git(self.kit, "commit", "-q", "-m", "kit")

        _write_file(
            self.deployment / "jiuwen_memory/construction/extractor_impl/llm_extractor.py",
            "PROMPT = 'extract'\n",
        )
        _write_file(
            self.deployment / "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py",
            "PROMPT = 'query rewrite'\n",
        )
        _write_file(
            self.deployment / "configs/suites/longmemeval_0804.yml",
            _MINIMAL_METHOD_CONFIG,
        )
        _git(self.deployment, "init", "-q")
        _git(self.deployment, "add", ".")
        _git(self.deployment, "commit", "-q", "-m", "sut")
        self.sut_commit = _git(self.deployment, "rev-parse", "HEAD")

        _write_file(self.deployment / "configs/suites/method_sources.txt", sources_text)
        sut_config = ROOT / "configs/sut/sut.mnemotree.yml"
        _write_file(
            self.deployment / "configs/sut/sut.mnemotree.yml",
            sut_config.read_text(encoding="utf-8"),
        )
        for rel_path in _METHOD_SOURCES:
            if rel_path.startswith("mem_eval/"):
                _write_file(self.deployment / rel_path, f"# fixture for {rel_path}\n")
        _write_file(
            self.deployment / "mem_eval/metrics/mem0_longmemeval_prompt.py",
            "ANSWER = 'answer'\n",
        )

        self.llm_keys = base / "llm.keys"
        self.embed_keys = base / "embed.keys"
        self.llm_keys.write_text("llm-secret\n", encoding="utf-8")
        self.embed_keys.write_text("embed-secret\n", encoding="utf-8")
        self.identity = self.deployment / ".release/identity.json"
        self.env = {
            **os.environ,
            "CHAT_MODEL": "test-model",
            "ANSWER_JUDGE_MODEL": "test-qa-model",
            "EXTRACT_REASONING_EFFORT": "low",
            "ANSWER_JUDGE_REASONING_EFFORT": "high",
            "ANSWER_JUDGE_THINKING_ENABLED": "true",
            "CHAT_TOKEN_LIMIT_ENABLED": "false",
            "QUERY_REWRITE_ENABLED": "false",
            "ANSWER_MAX_TOKENS": "16384",
            "JUDGE_MAX_TOKENS": "4096",
            "EMBED_MODEL": "test-embedding",
            "EMBED_DIMENSION": "1024",
            "CHAT_KEY_FILE": str(self.llm_keys),
            "EMBED_KEY_FILE": str(self.embed_keys),
            "CHAT_CONCURRENCY": "20",
            "CHAT_MAX_INFLIGHT_PER_KEY": "10",
            "CHAT_RPM_LIMIT": "60",
            "BGE_CONCURRENCY": "128",
            "BGE_MAX_INFLIGHT_PER_KEY": "128",
            "BGE_RPM_LIMIT": "2000",
            "BGE_TPM_LIMIT": "500000",
            "QA_CHAT_PORT": "18939",
            "BGE_PORT": "18937",
            "MEMORY_SUT_PORT": "18950",
        }

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "mem_eval.engine.identity.cli", *args],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def build(self) -> subprocess.CompletedProcess[str]:
        return self.run_cli(
            "build",
            "--kit-root",
            str(self.kit),
            "--deployment-root",
            str(self.deployment),
            "--sut-commit",
            self.sut_commit,
            "--dataset-sha256",
            HASH,
            "--sample-selection-sha256",
            SAMPLE_HASH,
            "--output",
            str(self.identity),
        )

    def test_build_verify_fields_and_tamper_detection(self) -> None:
        built = self.build()
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertTrue(self.identity.exists())

        verified = self.run_cli(
            "verify",
            "--deployment-root",
            str(self.deployment),
            "--identity-file",
            str(self.identity),
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)

        fields = self.run_cli("fields", "--identity-file", str(self.identity))
        self.assertEqual(fields.returncode, 0, fields.stderr)
        self.assertEqual(len(fields.stdout.strip().split("\t")), 6)

        _write_file(
            self.deployment / "mem_eval/metrics/mem0_longmemeval_prompt.py",
            "ANSWER = 'tampered'\n",
        )
        tampered = self.run_cli(
            "verify",
            "--deployment-root",
            str(self.deployment),
            "--identity-file",
            str(self.identity),
        )
        self.assertNotEqual(tampered.returncode, 0)
        self.assertIn("method sources", tampered.stderr)

    def test_dirty_kit_fails_closed(self) -> None:
        _write_file(self.kit / "untracked.txt", "dirty\n")
        built = self.build()
        self.assertNotEqual(built.returncode, 0)
        self.assertIn("clean Git worktree", built.stderr)

    def test_native_memory_identity_build_verify_and_config_tamper(self) -> None:
        self.env["CANONICAL_SUT_CONFIG"] = str(self.deployment / "configs/sut/sut.mnemotree.yml")
        built = self.build()
        self.assertEqual(built.returncode, 0, built.stderr)
        payload = json.loads(self.identity.read_text(encoding="utf-8"))
        self.assertEqual(payload["method_manifest"]["memory"]["memory_id"], "mnemotree")
        verified = self.run_cli(
            "verify",
            "--deployment-root",
            str(self.deployment),
            "--identity-file",
            str(self.identity),
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)

        config = self.deployment / "configs/suites/longmemeval_0804.yml"
        original = config.read_text(encoding="utf-8")
        config.write_text(
            original.replace("  add_infer: true", "  add_infer: false")
            + "native_test_semantic: changed\n",
            encoding="utf-8",
        )
        rejected = self.run_cli(
            "verify",
            "--deployment-root",
            str(self.deployment),
            "--identity-file",
            str(self.identity),
        )
        self.assertNotEqual(rejected.returncode, 0)


if __name__ == "__main__":
    unittest.main()
