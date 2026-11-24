from __future__ import annotations

import ast
import tempfile
import unittest

from pathlib import Path
from types import SimpleNamespace

from infra.memos.patches import preserve_retrieval_scores


def _extract_function(path: Path, name: str):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            module = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
            namespace: dict[str, object] = {}
            exec(compile(module, str(path), "exec"), namespace)
            return namespace[name]
    raise AssertionError(f"{name} was not found in {path}")


class PreserveRetrievalScoresPatchTests(unittest.TestCase):
    def test_disabled_and_noop_rerank_paths_keep_recall_relativity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source_root = Path(temporary)
            searcher_path = (
                source_root
                / "memos/memories/textual/tree_text_memory/retrieve/searcher.py"
            )
            noop_path = source_root / "memos/reranker/noop.py"
            searcher_path.parent.mkdir(parents=True)
            noop_path.parent.mkdir(parents=True)
            searcher_path.write_text(
                (
                    "class Searcher:\n"
                    "    def _maybe_rerank(self, enabled, *, query, graph_results, top_k, **kwargs):\n"
                    + preserve_retrieval_scores.SEARCHER_OLD
                    + """            query=query,
            graph_results=graph_results,
            top_k=top_k,
            **kwargs,
        )
"""
                ),
                encoding="utf-8",
            )
            noop_path.write_text(
                "class NoopReranker:\n"
                + "    def rerank(self, query, graph_results, top_k, **kwargs):\n"
                + preserve_retrieval_scores.NOOP_OLD,
                encoding="utf-8",
            )

            preserve_retrieval_scores.apply_patch(source_root)

            searcher_method = _extract_function(searcher_path, "_maybe_rerank")
            noop_method = _extract_function(noop_path, "rerank")
            item = SimpleNamespace(metadata=SimpleNamespace(relativity=0.82))
            searcher = SimpleNamespace(reranker=None)

            self.assertEqual(
                searcher_method(
                    searcher,
                    False,
                    query="query",
                    graph_results=[item],
                    top_k=10,
                ),
                [(item, 0.82)],
            )
            self.assertEqual(
                noop_method(
                    SimpleNamespace(),
                    query="query",
                    graph_results=[item],
                    top_k=10,
                ),
                [(item, 0.82)],
            )


if __name__ == "__main__":
    unittest.main()
