#!/usr/bin/env python3
"""Keep BGE-M3 requests compatible with providers that reject dimensions."""

from __future__ import annotations

import os
import sys

from pathlib import Path


ORIGINAL = '"embedding_dims": int(os.getenv("EMBEDDING_DIMENSION", "1024")),'
REPLACEMENT = '"embedding_dims": None,'


def _replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{path}: expected one patch anchor, found {count}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def apply_patch(source_root: Path) -> None:
    _replace_once(source_root / "memos/api/config.py", ORIGINAL, REPLACEMENT)


def verify_patch(source_root: Path) -> None:
    sys.path.insert(0, str(source_root))
    os.environ.update(
        {
            "MOS_EMBEDDER_BACKEND": "universal_api",
            "MOS_EMBEDDER_PROVIDER": "openai",
            "MOS_EMBEDDER_API_KEY": "build-time-placeholder",
            "MOS_EMBEDDER_MODEL": "BAAI/bge-m3",
            "MOS_EMBEDDER_API_BASE": "http://build.invalid/v1",
            "EMBEDDING_DIMENSION": "1024",
        }
    )
    from memos.api.config import APIConfig

    embedder = APIConfig.get_embedder_config()
    if embedder.get("backend") != "universal_api":
        raise RuntimeError(f"unexpected embedder backend: {embedder!r}")
    config = embedder.get("config")
    if not isinstance(config, dict) or config.get("embedding_dims") is not None:
        raise RuntimeError(f"BGE-M3 must not send dimensions: {config!r}")
    graph = APIConfig.get_neo4j_community_config("build-check")
    if graph.get("embedding_dimension") != 1024:
        raise RuntimeError(f"unexpected Neo4j vector dimension: {graph!r}")
    vec_config = graph.get("vec_config")
    vector_config = vec_config.get("config") if isinstance(vec_config, dict) else None
    if not isinstance(vector_config, dict) or vector_config.get("vector_dimension") != 1024:
        raise RuntimeError(f"unexpected Qdrant vector dimension: {graph!r}")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[2] != "--verify":
        raise SystemExit(
            "usage: disable_bge_m3_dimensions.py SOURCE_ROOT --verify"
        )
    source_root = Path(argv[1]).resolve()
    apply_patch(source_root)
    verify_patch(source_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
