#!/usr/bin/env python3
"""Preserve recall scores when reranking is disabled in the fixed MemOS tree."""

from __future__ import annotations

import sys

from pathlib import Path


SEARCHER_OLD = """        if not enabled or self.reranker is None:
            return [(item, 0.0) for item in graph_results[:top_k]]
        return self.reranker.rerank(
"""
SEARCHER_NEW = """        if not enabled or self.reranker is None:
            return [
                (
                    item,
                    getattr(item.metadata, "relativity", None) or 0.0,
                )
                for item in graph_results[:top_k]
            ]
        return self.reranker.rerank(
"""
NOOP_OLD = """        return [(item, 0.0) for item in graph_results[:top_k]]
"""
NOOP_NEW = """        return [
            (
                item,
                getattr(item.metadata, "relativity", None) or 0.0,
            )
            for item in graph_results[:top_k]
        ]
"""


def _replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{path}: expected one patch anchor, found {count}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def apply_patch(source_root: Path) -> None:
    _replace_once(
        source_root / "memos/memories/textual/tree_text_memory/retrieve/searcher.py",
        SEARCHER_OLD,
        SEARCHER_NEW,
    )
    _replace_once(
        source_root / "memos/reranker/noop.py",
        NOOP_OLD,
        NOOP_NEW,
    )


def verify_patch(source_root: Path) -> None:
    sys.path.insert(0, str(source_root))
    from memos.memories.textual.item import SearchedTreeNodeTextualMemoryMetadata, TextualMemoryItem
    from memos.memories.textual.tree_text_memory.retrieve.searcher import Searcher
    from memos.reranker.noop import NoopReranker

    item = TextualMemoryItem(
        memory="score propagation check",
        metadata=SearchedTreeNodeTextualMemoryMetadata(relativity=0.82),
    )
    expected = [(item, 0.82)]

    searcher = object.__new__(Searcher)
    searcher.reranker = None
    if searcher._maybe_rerank(
        False,
        query="build check",
        graph_results=[item],
        top_k=10,
    ) != expected:
        raise RuntimeError("rerank=false must preserve recall relativity")

    if NoopReranker().rerank(
        query="build check",
        graph_results=[item],
        top_k=10,
    ) != expected:
        raise RuntimeError("noop reranker must preserve recall relativity")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[2] != "--verify":
        raise SystemExit("usage: preserve_retrieval_scores.py SOURCE_ROOT --verify")
    source_root = Path(argv[1]).resolve()
    apply_patch(source_root)
    verify_patch(source_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
