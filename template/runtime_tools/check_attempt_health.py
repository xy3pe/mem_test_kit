#!/usr/bin/env python3
"""Classify retrieval infrastructure failures without scanning MemoryUnit prose.

The previous shell regex matched any line containing
``VectorIndexBuilder: ... failed``. INFO logs serialize full MemoryUnit content,
so ordinary phrases such as "failed appointment" could reject a completely
healthy attempt. This checker accepts only explicit degradation messages or
error-level infrastructure records and writes the matched reasons for audit.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


EXPLICIT_DEGRADATION = re.compile(
    r"Retriever\.recall degraded:.*channel=(?:vector|keyword)", re.IGNORECASE
)
FAILURE_LEVEL = re.compile(
    r"(?:^|[\s\[|])(?:WARNING|ERROR|CRITICAL)(?:[\s\]|:]|$)"
)
VECTOR_FAILURE = re.compile(
    r"VectorIndexBuilder:.*(?:failed|failure|exception|traceback)", re.IGNORECASE
)
EMBED_FAILURE = re.compile(r"Embedder\.embed failed", re.IGNORECASE)
KNOWN_BACKEND_FAILURE = re.compile(
    r"left side of ['\"]?in['\"]? must be a field reference|Illegal uri:",
    re.IGNORECASE,
)


def reason_for(line: str) -> str | None:
    if EXPLICIT_DEGRADATION.search(line):
        return "retriever_channel_degraded"
    vector_match = VECTOR_FAILURE.search(line)
    if vector_match and FAILURE_LEVEL.search(line[: vector_match.start()]):
        return "vector_index_builder_error"
    embed_match = EMBED_FAILURE.search(line)
    if embed_match and FAILURE_LEVEL.search(line[: embed_match.start()]):
        return "embedder_error"
    backend_match = KNOWN_BACKEND_FAILURE.search(line)
    if backend_match and (
        FAILURE_LEVEL.search(line[: backend_match.start()])
        or line.startswith("Traceback")
    ):
        return "backend_query_error"
    return None


def main() -> int:
    if len(sys.argv) != 3:
        print(f"usage: {sys.argv[0]} RUN_LOG AUDIT_JSON", file=sys.stderr)
        return 2
    log_path = Path(sys.argv[1])
    audit_path = Path(sys.argv[2])
    matches: list[dict[str, object]] = []
    if log_path.exists():
        for lineno, line in enumerate(
            log_path.read_text(encoding="utf-8", errors="replace").splitlines(),
            start=1,
        ):
            reason = reason_for(line)
            if reason:
                matches.append(
                    {"line": lineno, "reason": reason, "text": line[:500]}
                )
    payload = {
        "healthy": not matches,
        "log": str(log_path),
        "matches": matches,
    }
    audit_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0 if not matches else 1


if __name__ == "__main__":
    raise SystemExit(main())
