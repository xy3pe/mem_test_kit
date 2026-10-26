import tempfile
import unittest
from pathlib import Path

from template.evaluation.contracts.method_manifest import (
    MethodManifestError,
    materialize_method_manifest,
    materialize_method_sources,
    method_fingerprint,
)
from template.evaluation.contracts.specs import (
    ChatModelSpec,
    DatasetSpec,
    EmbeddingModelSpec,
    MemorySpec,
    MethodManifest,
    PromptSpec,
    ProtocolSpec,
    TokenLimit,
)

HASH = "a" * 64


def manifest(allowlist: dict[str, str]) -> MethodManifest:
    return MethodManifest(
        schema_version=1,
        method_id="longmemeval",
        method_version="1",
        dataset=DatasetSpec("longmemeval", "s", HASH),
        protocol=ProtocolSpec("full-stack", "1"),
        memory=MemorySpec("jiuwen-memory", "1", HASH, ("infer",)),
        prompts={"extract": PromptSpec("extract", "1", HASH)},
        chat_models={
            "extract": ChatModelSpec(
                "gpt-test",
                "high",
                max_tokens=TokenLimit(False),
            )
        },
        stage_request_profiles={"extract": "extract-v1"},
        embedding_model=EmbeddingModelSpec("bge-test", batch_size=16),
        request_contract_version="1",
        code_allowlist=allowlist,
    )


class MethodManifestTests(unittest.TestCase):
    def test_allowlisted_source_change_updates_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "extract.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "retry.py").write_text("RETRIES = 1\n", encoding="utf-8")
            initial = materialize_method_manifest(
                manifest({"extract.py": f"sha256:{HASH}"}), root
            )
            before = method_fingerprint(initial)
            (root / "extract.py").write_text("VALUE = 2\n", encoding="utf-8")
            changed = materialize_method_manifest(initial, root)
            self.assertNotEqual(before, method_fingerprint(changed))

            (root / "extract.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "retry.py").write_text("RETRIES = 99\n", encoding="utf-8")
            unchanged = materialize_method_manifest(initial, root)
            self.assertEqual(before, method_fingerprint(unchanged))

    def test_missing_or_escaping_source_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(MethodManifestError):
                materialize_method_sources(root, ["missing.py"])
            with self.assertRaises(MethodManifestError):
                materialize_method_sources(root, ["../outside.py"])

    def test_materialization_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.py").write_text("A = 1\n", encoding="utf-8")
            first = materialize_method_sources(root, ["a.py"])
            second = materialize_method_sources(root, ["a.py"])
            self.assertEqual(first, second)
            self.assertRegex(first["a.py"], r"^sha256:[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
