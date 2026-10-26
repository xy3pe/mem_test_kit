import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from template.evaluation.storage.artifact_store import (
    ArtifactError,
    ArtifactIntegrityError,
    ArtifactStore,
)


class ArtifactStoreTests(unittest.TestCase):
    def test_put_validate_and_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(directory)
            ref = store.put_bytes("sample/result.txt", b"hello")
            store.validate(ref)
            self.assertEqual(ref.size, 5)
            self.assertEqual(Path(directory, ref.path).read_bytes(), b"hello")
            with self.assertRaises(ArtifactIntegrityError):
                store.put_bytes(ref.path, b"replacement")

    def test_hash_and_size_mismatch_are_detected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(directory)
            ref = store.put_bytes("result.txt", b"hello")
            Path(directory, ref.path).write_bytes(b"tampered")
            with self.assertRaises(ArtifactIntegrityError):
                store.validate(ref)

    def test_path_traversal_and_backslash_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(directory)
            for path in ("../outside", "/absolute", "nested\\file"):
                with self.subTest(path=path), self.assertRaises(ArtifactError):
                    store.put_bytes(path, b"x")

    def test_replace_failure_removes_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(directory)
            with patch(
                "template.evaluation.storage.artifact_store.os.replace",
                side_effect=OSError("publish failed"),
            ):
                with self.assertRaises(OSError):
                    store.put_bytes("failed/result.txt", b"x")
            leftovers = list(Path(directory).rglob("*.tmp"))
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
