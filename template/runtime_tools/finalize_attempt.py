#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} ATTEMPT_DIR", file=sys.stderr)
        return 2
    attempt = Path(sys.argv[1])
    required = (
        attempt / "result.json",
        attempt / "api_audit.jsonl",
        attempt / "artifacts" / "artifact_manifest.json",
        attempt / "artifacts" / "pre_dedup_candidates.json",
        attempt / "artifacts" / "persisted_memory_units.json",
        attempt / "artifacts" / "retrieval_audit.json",
    )
    for path in required:
        if not path.is_file() or path.stat().st_size <= 0:
            raise ValueError(f"missing required attempt artifact: {path}")

    result = json.loads(required[0].read_text(encoding="utf-8"))
    artifact_manifest = json.loads(required[2].read_text(encoding="utf-8"))
    api_rows = [
        json.loads(line)
        for line in required[1].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    categories = Counter(str(row.get("category", "")) for row in api_rows)
    manifest = {
        "schema_version": 1,
        "query_id": result.get("cases", [{}])[0].get("query_id", ""),
        "api_audit_rows": len(api_rows),
        "api_categories": dict(sorted(categories.items())),
        "pre_dedup_candidate_count": artifact_manifest.get(
            "pre_dedup_candidate_count"
        ),
        "pre_dedup_memory_unit_count": artifact_manifest.get(
            "pre_dedup_memory_unit_count"
        ),
        "persisted_memory_unit_count": artifact_manifest.get(
            "persisted_memory_unit_count"
        ),
        "storage_recall_call_count": artifact_manifest.get(
            "storage_recall_call_count"
        ),
        "files": {
            str(path.relative_to(attempt)): {
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
            }
            for path in required
        },
    }
    (attempt / "attempt_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
