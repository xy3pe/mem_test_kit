"""Unit tests for ArtifactStore, profile_yaml, and canonical_artifacts."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from mem_eval.storage import profile_yaml
from mem_eval.storage.artifact_store import (
    ArtifactError,
    ArtifactIntegrityError,
    ArtifactStore,
)
from mem_eval.storage.canonical_artifacts import (
    freeze_canonical_artifacts,
    write_final_hashes,
)


def test_put_validate_and_no_overwrite(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    ref = store.put_bytes("sample/result.txt", b"hello")
    store.validate(ref)
    assert ref.size == 5
    assert (tmp_path / ref.path).read_bytes() == b"hello"
    with pytest.raises(ArtifactIntegrityError):
        store.put_bytes(ref.path, b"replacement")


def test_hash_and_size_mismatch_are_detected(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    ref = store.put_bytes("result.txt", b"hello")
    (tmp_path / ref.path).write_bytes(b"tampered")
    with pytest.raises(ArtifactIntegrityError):
        store.validate(ref)


def test_path_traversal_and_backslash_are_rejected(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    for bad_path in ("../outside", "/absolute", "nested\\file"):
        with pytest.raises(ArtifactError):
            store.put_bytes(bad_path, b"x")


def test_replace_failure_removes_temporary_file(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    with (
        patch("mem_eval.storage.artifact_store.os.replace", side_effect=OSError("publish failed")),
        pytest.raises(OSError, match="publish failed"),
    ):
        store.put_bytes("failed/result.txt", b"x")
    assert list(tmp_path.rglob("*.tmp")) == []


def test_put_json_read_json_and_port_methods(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    ref = store.put_json("meta/info.json", {"b": 1, "a": 2})
    assert store.read_json(ref) == {"a": 2, "b": 1}
    digest = store.write_artifact("raw/blob.bin", b"payload")
    assert len(digest) == 64
    assert store.read_artifact("raw/blob.bin") == b"payload"


def test_profile_yaml_store_load_and_freeze(tmp_path: Path) -> None:
    sha = profile_yaml.store(tmp_path, {"alpha": 1, "beta": [2, 3]})
    assert profile_yaml.load(tmp_path, sha) == {"alpha": 1, "beta": [2, 3]}
    snap = profile_yaml.freeze(tmp_path, "daily", {"x": True})
    raw = profile_yaml.read_snapshot(tmp_path, snap)
    assert b"x: true" in raw


def test_canonical_artifacts_freeze_and_final_hashes(tmp_path: Path) -> None:
    attempt_dir = tmp_path / "samples" / "s000" / "attempt1"
    art_dir = attempt_dir / "artifacts"
    art_dir.mkdir(parents=True)
    (tmp_path / "samples" / "s000" / "canonical_attempt.txt").write_text("1\n", encoding="utf-8")
    (attempt_dir / "attempt_manifest.json").write_text(
        json.dumps({"query_id": "q0", "persisted_memory_unit_count": 3, "files": {}}),
        encoding="utf-8",
    )
    for name in (
        "pre_dedup_candidates.json",
        "persisted_memory_units.json",
        "retrieval_audit.json",
        "artifact_manifest.json",
    ):
        (art_dir / name).write_text("{}\n", encoding="utf-8")
    manifest = freeze_canonical_artifacts(tmp_path, [0])
    assert manifest["canonical_samples"] == 1
    hashes = write_final_hashes(tmp_path, ["runtime/canonical_artifact_manifest.json"])
    assert len(hashes["runtime/canonical_artifact_manifest.json"]) == 64
