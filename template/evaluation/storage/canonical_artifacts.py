"""Freeze canonical attempt artifacts and final run hashes."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Iterable, Mapping


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(raw)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def freeze_canonical_artifacts(
    experiment_root: str | Path,
    sample_ids: Iterable[int],
) -> dict[str, object]:
    exp = Path(experiment_root)
    rows: list[dict[str, object]] = []
    for sample in sorted(set(sample_ids)):
        sample_dir = exp / "samples" / f"s{sample:03d}"
        if not sample_dir.is_dir():
            raise ValueError(f"sample {sample}: missing sample directory")
        canonical_path = sample_dir / "canonical_attempt.txt"
        if not canonical_path.is_file() or canonical_path.stat().st_size <= 0:
            raise ValueError(
                f"sample {sample}: missing canonical attempt projection"
            )
        attempt_number = int(canonical_path.read_text().strip())
        attempt_dir = sample_dir / f"attempt{attempt_number}"
        manifest_path = attempt_dir / "attempt_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        required = (
            attempt_dir / "artifacts" / "pre_dedup_candidates.json",
            attempt_dir / "artifacts" / "persisted_memory_units.json",
            attempt_dir / "artifacts" / "retrieval_audit.json",
            attempt_dir / "artifacts" / "artifact_manifest.json",
        )
        if any(
            not path.is_file() or path.stat().st_size <= 0 for path in required
        ):
            raise ValueError(
                f"sample {sample}: incomplete canonical artifacts"
            )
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
    payload: dict[str, object] = {
        "schema_version": 1,
        "canonical_samples": len(rows),
        "samples": rows,
    }
    _atomic_write_json(
        exp / "runtime" / "canonical_artifact_manifest.json",
        payload,
    )
    return payload


def write_final_hashes(
    experiment_root: str | Path,
    relative_paths: Iterable[str],
) -> dict[str, str]:
    exp = Path(experiment_root)
    hashes = {
        relative: sha256_file(exp / relative)
        for relative in relative_paths
    }
    lines = [f"{digest}  {relative}\n" for relative, digest in hashes.items()]
    (exp / "runtime" / "final_hashes.txt").write_text(
        "".join(lines),
        encoding="utf-8",
    )
    return hashes


__all__ = [
    "freeze_canonical_artifacts",
    "sha256_file",
    "write_final_hashes",
]
