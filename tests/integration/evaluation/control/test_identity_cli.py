import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
HASH = "a" * 64
SAMPLE_HASH = "b" * 64


def git(root: Path, *args: str) -> str:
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


def write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class IdentityCliIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.kit = base / "kit"
        self.deployment = base / "deployment"
        self.kit.mkdir()
        self.deployment.mkdir()

        contract = ROOT / "template/evaluation/configs/deployment_contract.json"
        shutil.copytree(
            ROOT / "template/evaluation",
            self.kit / "template/evaluation",
            dirs_exist_ok=True,
        )
        write_file(
            self.kit / "template/evaluation/configs/deployment_contract.json",
            contract.read_text(encoding="utf-8"),
        )
        sources = "\n".join(
            (
                "evaluation/configs/longmemeval_0804.yml",
                "evaluation/metrics/mem0_longmemeval_prompt.py",
                "evaluation/contracts/benchmark.py",
                "evaluation/contracts/qa_prompt_profiles.py",
                "evaluation/contracts/task_protocol.py",
                "evaluation/model_access/task_protocols.py",
                "evaluation/model_access/task_protocol_runner.py",
                "evaluation/model_access/dataset_protocols/longmemeval.py",
                "evaluation/model_access/dataset_protocols/locomo_refined.py",
                "evaluation/model_access/dataset_protocols/personamem.py",
                "evaluation/model_access/dataset_protocols/beam.py",
                "evaluation/model_access/dataset_protocols/qa_prompt_profiles.py",
                "evaluation/model_access/dataset_protocols/registry.py",
                "jiuwen_memory/construction/extractor_impl/llm_extractor.py",
                "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py",
            )
        ) + "\n"
        write_file(
            self.kit / "template/evaluation/configs/method_sources.txt", sources
        )
        write_file(
            self.kit / "template/evaluation/configs/longmemeval_0804.yml",
            "globals:\n"
            "  chunk_size: 1024\n"
            "  construction_llm_max_attempts: 4\n"
            "  qa_llm_max_attempts: 6\n"
            "  empty_output_max_attempts: 2\n"
            "  embedding_max_attempts: 4\n",
        )
        git(self.kit, "init", "-q")
        git(self.kit, "add", ".")
        git(self.kit, "commit", "-q", "-m", "kit")

        write_file(
            self.deployment / "jiuwen_memory/construction/extractor_impl/llm_extractor.py",
            "PROMPT = 'extract'\n",
        )
        write_file(
            self.deployment
            / "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py",
            "PROMPT = 'query rewrite'\n",
        )
        write_file(
            self.deployment / "evaluation/configs/longmemeval_0804.yml",
            "globals:\n"
            "  chunk_size: 1024\n"
            "  construction_llm_max_attempts: 4\n"
            "  qa_llm_max_attempts: 6\n"
            "  empty_output_max_attempts: 2\n"
            "  embedding_max_attempts: 4\n",
        )
        git(self.deployment, "init", "-q")
        git(self.deployment, "add", ".")
        git(self.deployment, "commit", "-q", "-m", "sut")
        self.sut_commit = git(self.deployment, "rev-parse", "HEAD")

        shutil.copytree(
            ROOT / "template/evaluation",
            self.deployment / "evaluation",
            dirs_exist_ok=True,
        )
        write_file(
            self.deployment / "evaluation/configs/method_sources.txt", sources
        )
        write_file(
            self.deployment / "evaluation/metrics/mem0_longmemeval_prompt.py",
            "ANSWER = 'answer'\n",
        )

        self.llm_keys = base / "llm.keys"
        self.embed_keys = base / "embed.keys"
        self.llm_keys.write_text("llm-secret\n", encoding="utf-8")
        self.embed_keys.write_text("embed-secret\n", encoding="utf-8")
        self.identity = self.deployment / ".release/identity.json"
        self.env = {
            **os.environ,
            "PYTHONPATH": str(self.deployment),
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
            [sys.executable, "-m", "evaluation.control.identity_cli", *args],
            cwd=self.deployment,
            env=self.env,
            capture_output=True,
            text=True,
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

        fields = self.run_cli(
            "fields", "--identity-file", str(self.identity)
        )
        self.assertEqual(fields.returncode, 0, fields.stderr)
        self.assertEqual(len(fields.stdout.strip().split("\t")), 6)

        write_file(
            self.deployment / "evaluation/metrics/mem0_longmemeval_prompt.py",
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
        write_file(self.kit / "untracked.txt", "dirty\n")
        built = self.build()
        self.assertNotEqual(built.returncode, 0)
        self.assertIn("clean Git worktree", built.stderr)

    def test_native_memory_identity_build_verify_and_config_tamper(self):
        self.env["CANONICAL_SUT_CONFIG"] = str(self.deployment / "evaluation/configs/sut.mnemotree.yml")
        built = self.build()
        self.assertEqual(built.returncode, 0, built.stderr)
        payload = json.loads(self.identity.read_text())
        self.assertEqual(payload["method_manifest"]["memory"]["memory_id"], "mnemotree")
        verified = self.run_cli("verify", "--deployment-root", str(self.deployment), "--identity-file", str(self.identity))
        self.assertEqual(verified.returncode, 0, verified.stderr)
        config = self.deployment / "evaluation/configs/longmemeval_0804.yml"
        config.write_text(config.read_text().replace("  add_infer: true", "  add_infer: false"))
        # Some fixtures have no infer field; a semantic field always changes the config.
        with config.open("a") as handle:
            handle.write("native_test_semantic: changed\n")
        rejected = self.run_cli("verify", "--deployment-root", str(self.deployment), "--identity-file", str(self.identity))
        self.assertNotEqual(rejected.returncode, 0)


if __name__ == "__main__":
    unittest.main()
