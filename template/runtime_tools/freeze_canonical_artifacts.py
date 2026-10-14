#!/usr/bin/env python3
"""Freeze the exact canonical attempt and its lossless MemoryUnit artifacts."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} EXP_DIR", file=sys.stderr)
        return 2
    exp = Path(sys.argv[1])
    rows: list[dict[str, object]] = []
    for sample in range(500):
        sample_dirs = list(exp.glob(f"shards/shard*/samples/s{sample:03d}"))
        if len(sample_dirs) != 1:
            raise ValueError(f"sample {sample}: expected one sample directory")
        sample_dir = sample_dirs[0]
        attempt_number = int(
            (sample_dir / "canonical_attempt.txt").read_text().strip()
        )
        attempt_dir = sample_dir / f"attempt{attempt_number}"
        manifest_path = attempt_dir / "attempt_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        required = (
            attempt_dir / "artifacts" / "pre_dedup_candidates.json",
            attempt_dir / "artifacts" / "persisted_memory_units.json",
            attempt_dir / "artifacts" / "retrieval_audit.json",
            attempt_dir / "artifacts" / "artifact_manifest.json",
        )
        if any(not path.is_file() or path.stat().st_size <= 0 for path in required):
            raise ValueError(f"sample {sample}: incomplete canonical artifacts")
        rows.append(
            {
                "sample": sample,
                "query_id": manifest.get("query_id"),
                "canonical_attempt": attempt_number,
                "attempt_dir": str(attempt_dir.relative_to(exp)),
                "attempt_manifest_sha256": sha256_file(manifest_path),
                "persisted_memory_unit_count": manifest.get(
                    "persisted_memory_unit_count"
                ),
                "files": manifest.get("files"),
            }
        )
    output = exp / "runtime" / "canonical_artifact_manifest.json"
    output.write_text(
        json.dumps(
            {"schema_version": 1, "canonical_samples": len(rows), "samples": rows},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
