from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


MODULE_PATH = (
    Path(__file__).parents[1]
    / "template"
    / "runtime_tools"
    / "check_attempt_health.py"
)
SPEC = importlib.util.spec_from_file_location("check_attempt_health", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class AttemptHealthTests(unittest.TestCase):
    def test_memory_content_with_failed_is_healthy(self) -> None:
        line = (
            "2026-08-24 01:02:03 INFO VectorIndexBuilder: prepared "
            "MemoryUnit(content='fees for failed appointments')"
        )
        self.assertIsNone(MODULE.reason_for(line))

    def test_warning_level_vector_failure_is_rejected(self) -> None:
        line = "2026-08-24 01:02:03 WARNING VectorIndexBuilder: insert failed"
        self.assertEqual(MODULE.reason_for(line), "vector_index_builder_error")

    def test_failure_words_after_info_marker_do_not_fake_severity(self) -> None:
        line = (
            "INFO VectorIndexBuilder: MemoryUnit content says "
            "'WARNING: my appointment failed'"
        )
        self.assertIsNone(MODULE.reason_for(line))

    def test_explicit_channel_degradation_is_rejected(self) -> None:
        line = "Retriever.recall degraded: timeout channel=vector"
        self.assertEqual(MODULE.reason_for(line), "retriever_channel_degraded")

    def test_info_level_backend_words_are_not_rejected(self) -> None:
        line = "INFO user said: Illegal uri: was the error printed yesterday"
        self.assertIsNone(MODULE.reason_for(line))


if __name__ == "__main__":
    unittest.main()
