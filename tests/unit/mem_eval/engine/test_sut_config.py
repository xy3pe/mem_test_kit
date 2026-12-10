"""Unit tests for ``mem_eval.engine.sut_config`` SUT and comparison evaluator loaders."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mem_eval.common.contracts.native_suts import native_semantics
from mem_eval.common.contracts.specs import canonical_sha256
from mem_eval.engine.sut_config import SUTConfigError, load_evaluator_config, load_sut_config

ROOT = Path(__file__).resolve().parents[4]


class SUTConfigTests(unittest.TestCase):
    def test_all_native_templates_match_real_service_semantics(self) -> None:
        for kind in ("resurface", "mnemotree", "starwing"):
            config = load_sut_config(ROOT / f"configs/sut/sut.{kind}.yml")
            self.assertEqual(
                config.spec.semantic_config_sha256,
                canonical_sha256(native_semantics(kind)),
            )

    def test_loads_fixed_third_party_configuration(self) -> None:
        source = (ROOT / "configs/sut/sut.mnemotree.yml").read_text(encoding="utf-8")
        source = source.replace("REPLACE_WITH_EFFECTIVE_CONFIG_SHA256", "a" * 64)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sut.yml"
            path.write_text(source, encoding="utf-8")
            config = load_sut_config(path)
        self.assertEqual(config.spec.kind, "mnemotree")
        self.assertEqual(config.spec.commit, "6571649e7006bc30c721f708ca3336fbd9a9f196")

    def test_rejects_unknown_runtime_field(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sut.yml"
            path.write_text(
                "schema_version: 1\n"
                "sut: {kind: jiuwen, repository: repo, commit: abcdef0, "
                "semantic_config_sha256: REPLACE}\n"
                "runtime: {transport: http, base_url: http://x, timeout_seconds: 1, retry: 2}\n",
                encoding="utf-8",
            )
            with self.assertRaises(SUTConfigError):
                load_sut_config(path)

    def test_comparison_profile_is_frozen(self) -> None:
        config = load_evaluator_config(ROOT / "configs/suites/evaluator.comparison.yml")
        self.assertEqual(config.top_ns, (100,))
        self.assertEqual(config.retrieval_input, "question_only")

    def test_rejects_nonpositive_cutoffs(self) -> None:
        source = (ROOT / "configs/suites/evaluator.comparison.yml").read_text(encoding="utf-8")
        source = source.replace("[100]", "[-1, 0, 10]")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evaluator.yml"
            path.write_text(source, encoding="utf-8")
            with self.assertRaisesRegex(SUTConfigError, "exactly"):
                load_evaluator_config(path)


if __name__ == "__main__":
    unittest.main()
