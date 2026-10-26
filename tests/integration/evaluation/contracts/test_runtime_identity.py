import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from template.evaluation.contracts.runtime_identity import (
    ReleaseIdentityError,
    resolve_release_identity,
    runtime_deployment_id,
    runtime_policy_revision,
)
from template.evaluation.contracts.specs import DeploymentContract, ProviderPolicy

HASH = "c" * 64


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Phase Zero",
            "-c",
            "user.email=phase0@example.invalid",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def deployment_contract() -> DeploymentContract:
    return DeploymentContract(
        schema_version=1,
        topology=("llm-gateway", "embedding-gateway"),
        processes=("llm", "embedding"),
        routes=("POST /v1/chat/completions", "POST /v1/embeddings"),
        listeners=("127.0.0.1:4100", "127.0.0.1:4101"),
        runtime_config_schema_sha256=HASH,
        cache_schema_sha256=HASH,
    )


def policy(max_concurrency: int) -> ProviderPolicy:
    return ProviderPolicy(
        provider="llm",
        max_concurrency=max_concurrency,
        max_inflight_per_key=10,
        rpm_limit=60,
        tpm_limit=0,
        business_attempts={"answer": {"max_attempts": 3}},
        request_timeout_seconds=180,
        backoff_seconds=(1, 2, 4),
        rate_limit_cooldown_seconds=60,
        key_pool_revision="opaque-revision",
        cache_mode="read-write",
        cache_reader_connections=2,
    )


class ReleaseIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        git(self.root, "init", "-q")
        (self.root / "deployment.json").write_text("{}\n", encoding="utf-8")
        git(self.root, "add", "deployment.json")
        git(self.root, "commit", "-q", "-m", "initial")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_clean_commit_is_reproducible_and_contract_is_tracked(self) -> None:
        sut_commit = "a" * 40
        first = resolve_release_identity(
            self.root, ["deployment.json"], sut_commit_sha=sut_commit
        )
        second = resolve_release_identity(
            self.root,
            ["deployment.json"],
            expected_commit=first.commit_sha,
            sut_commit_sha=sut_commit,
        )
        self.assertEqual(first, second)
        self.assertFalse(first.dirty)

    def test_dirty_untracked_and_wrong_commit_fail_closed(self) -> None:
        identity = resolve_release_identity(
            self.root, ["deployment.json"], sut_commit_sha="a" * 40
        )
        (self.root / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(ReleaseIdentityError):
            resolve_release_identity(
                self.root, ["deployment.json"], sut_commit_sha="a" * 40
            )
        (self.root / "untracked.txt").unlink()
        with self.assertRaises(ReleaseIdentityError):
            resolve_release_identity(
                self.root,
                ["deployment.json"],
                expected_commit="d" * 40,
                sut_commit_sha="a" * 40,
            )
        self.assertTrue(identity.commit_sha)

    def test_hot_policy_does_not_change_deployment_id(self) -> None:
        identity = resolve_release_identity(
            self.root, ["deployment.json"], sut_commit_sha="a" * 40
        )
        contract = deployment_contract()
        deployment_id = runtime_deployment_id(identity, contract)
        first_policy = policy(20)
        second_policy = replace(first_policy, max_concurrency=32)
        self.assertEqual(deployment_id, runtime_deployment_id(identity, contract))
        self.assertNotEqual(
            runtime_policy_revision(first_policy),
            runtime_policy_revision(second_policy),
        )

    def test_sut_commit_changes_deployment_id(self) -> None:
        first = resolve_release_identity(
            self.root, ["deployment.json"], sut_commit_sha="a" * 40
        )
        second = resolve_release_identity(
            self.root, ["deployment.json"], sut_commit_sha="b" * 40
        )
        contract = deployment_contract()
        self.assertNotEqual(
            runtime_deployment_id(first, contract),
            runtime_deployment_id(second, contract),
        )


if __name__ == "__main__":
    unittest.main()
