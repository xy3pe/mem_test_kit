from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MODULE_PATH = ROOT / "infra/competition_query_chunk_fusion/query_chunker.py"
MODULE_NAME = "competition_query_chunk_fusion_test_query_chunker"

_spec = importlib.util.spec_from_file_location(MODULE_NAME, MODULE_PATH)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"cannot load {MODULE_PATH}")
module = importlib.util.module_from_spec(_spec)
sys.modules[MODULE_NAME] = module
_spec.loader.exec_module(module)

chunk_query = module.chunk_query
QUERY_CHUNK_MAX_CHARS = module.QUERY_CHUNK_MAX_CHARS
QUERY_CHUNK_MAX_CHUNKS = module.QUERY_CHUNK_MAX_CHUNKS


class QueryChunkerTests(unittest.TestCase):
    def test_short_query_remains_one_chunk(self) -> None:
        plan = chunk_query("Who moved to Shanghai?")

        self.assertEqual(plan.chunks, ("Who moved to Shanghai?",))
        self.assertFalse(plan.truncated)

    def test_long_query_keeps_first_32_chunks_without_error(self) -> None:
        query = "\n".join(
            f"paragraph-{index:03d} " + ("记忆内容" * 24) + "。" for index in range(1000)
        )
        plan = chunk_query(query)

        self.assertGreater(plan.original_chunk_count, QUERY_CHUNK_MAX_CHUNKS)
        self.assertEqual(len(plan.chunks), QUERY_CHUNK_MAX_CHUNKS)
        self.assertTrue(plan.truncated)
        self.assertGreater(plan.dropped_chunks, 0)
        self.assertIn("paragraph-000", plan.chunks[0])
        self.assertNotIn("paragraph-999", plan.chunks[-1])
        self.assertTrue(all(len(chunk) <= QUERY_CHUNK_MAX_CHARS for chunk in plan.chunks))

    def test_hard_split_preserves_overlap(self) -> None:
        plan = chunk_query("x" * 10000)

        self.assertGreaterEqual(len(plan.chunks), 3)
        self.assertEqual(plan.chunks[0][-128:], plan.chunks[1][:128])
        self.assertTrue(all(len(chunk) <= QUERY_CHUNK_MAX_CHARS for chunk in plan.chunks))

    def test_paragraph_and_sentence_boundaries_are_preferred(self) -> None:
        query = ("第一句话。" * 800) + "\n\n" + ("Second sentence. " * 800)
        plan = chunk_query(query)

        self.assertGreater(len(plan.chunks), 1)
        self.assertTrue(all(chunk.endswith(("。", ".")) for chunk in plan.chunks[:-1]))

    def test_empty_text_returns_no_chunks(self) -> None:
        plan = chunk_query(" \n\t ")

        self.assertEqual(plan.chunks, ())
        self.assertFalse(plan.truncated)


if __name__ == "__main__":
    unittest.main()
