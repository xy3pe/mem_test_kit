import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[4]
for _p in (str(REPO_ROOT / "local-mini8"), str(REPO_ROOT / "template")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import daily_prune  # noqa: E402
import failure_diagnosis  # noqa: E402
from template.evaluation.control import console_sdk_profile as sdk  # noqa: E402
from template.evaluation.control.canonical_launcher import (  # noqa: E402
    history_build_path,
    history_query_index_path,
)
from template.evaluation.scripts.canonical_job_worker import (  # noqa: E402
    _RUNNING_METRICS_FLUSH_SECONDS,
    _RUNNING_METRICS_FLUSH_TURNS,
    _build_query_index_payload,
    _load_query_build_payload,
    _provenance_index,
    _should_flush_running_metrics,
    _write_json,
)


class WorkerMetricsFlushTests(unittest.TestCase):
    def test_write_json_respects_fsync_and_already_snapshotted_flags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "add_metrics.json"
            with patch.object(os, "fsync", wraps=os.fsync) as fsync_spy:
                _write_json(path, {"status": "running", "turns": [1]}, fsync=False, indent=None)
                self.assertEqual(fsync_spy.call_count, 0)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "running")

                _write_json(path, {"status": "completed", "turns": [1]}, fsync=True)
                self.assertEqual(fsync_spy.call_count, 1)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "completed")

            with patch("template.evaluation.scripts.canonical_job_worker.snapshot_value") as snap_mock:
                _write_json(path, {"ok": True}, fsync=False, indent=None, already_snapshotted=True)
                snap_mock.assert_not_called()

    def test_running_metrics_throttle_policy(self) -> None:
        self.assertTrue(_should_flush_running_metrics(1, 0.0, 0.1))
        self.assertFalse(_should_flush_running_metrics(2, 0.1, 0.2))
        self.assertFalse(_should_flush_running_metrics(_RUNNING_METRICS_FLUSH_TURNS - 1, 0.1, 1.0))
        self.assertTrue(_should_flush_running_metrics(_RUNNING_METRICS_FLUSH_TURNS, 0.1, 1.0))
        self.assertTrue(
            _should_flush_running_metrics(2, 0.1, 0.1 + _RUNNING_METRICS_FLUSH_SECONDS)
        )

    def test_query_index_matches_full_history_build_and_avoids_reading_observer_blob(self) -> None:
        persisted = [
            {
                "id": "u1",
                "segments": [{"content": "First fact about Tokyo"}],
                "temporal": {"t_message": "2023-10-15T20:50:05+00:00"},
                "system_metadata": {"session_id": "s1", "turn_id": "t1", "speaker": "user"},
            },
            {
                "id": "u2",
                "provenance": ["u1"],
                "segments": [{"content": "Merged summary " + ("x" * 450)}],
                "temporal": {"t_event": "2023-10-14T00:00:00", "t_message": "2023-10-15T20:50:10+00:00"},
                "system_metadata": {"session_id": "s1", "turn_id": "t2"},
            },
        ]
        key2ids = {"e1": ["u1"]}
        key_sessions = {"e1": ["s1"]}
        full_build = {
            "history_id": "h1",
            "key2ids": key2ids,
            "key_sessions": key_sessions,
            "persisted_units": persisted,
            "observer": {"huge": ["trace"] * 50},
        }
        qidx = _build_query_index_payload(
            "h1",
            key_sessions=key_sessions,
            key2ids=key2ids,
            persisted_payloads=persisted,
        )
        self.assertEqual(_provenance_index(qidx), _provenance_index(full_build))
        self.assertEqual(
            qidx["units_by_id"],
            failure_diagnosis.extract_history_build_index(full_build)["units_by_id"],
        )
        self.assertNotIn("observer", qidx)
        self.assertIn("artifacts/canonical/history-query-indexes", daily_prune._HEAVY_SUBDIRS)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Only query index exists (no full history-builds file needed for query lookup).
            _write_json(root / history_query_index_path("h1"), qidx, fsync=False, indent=None)
            loaded = _load_query_build_payload(root, "h1", allow_index=True)
            self.assertEqual(loaded["provenance_index"], {"u1": ["e1"], "u2": ["e1"]})

            # Fallback to full history-builds when index is missing or disabled.
            _write_json(root / history_build_path("h2"), full_build, fsync=False, indent=None)
            loaded_full = _load_query_build_payload(root, "h2", allow_index=True)
            self.assertEqual(loaded_full["history_id"], "h1")
            self.assertIn("observer", loaded_full)

    def test_console_sdk_profile_defaults_align_with_eval_storage_settings(self) -> None:
        self.assertIsInstance(sdk.EXAMPLE["fulltext_store"]["default"]["params"]["refresh"], str)
        self.assertEqual(sdk.EXAMPLE["fulltext_store"]["default"]["params"]["refresh"], "false")
        self.assertEqual(sdk.EXAMPLE["fulltext_store"]["schema_entities"]["params"]["refresh"], "false")
        self.assertEqual(sdk.EXAMPLE["vector_store"]["default"]["params"]["metric_type"], "IP")
        self.assertEqual(sdk.EXAMPLE["vector_store"]["schema_entities"]["params"]["metric_type"], "IP")
        catalog = sdk.catalog()
        self.assertIn("yaml", catalog)
        self.assertIn("refresh: 'false'", catalog["yaml"])
        self.assertIn("metric_type: IP", catalog["yaml"])


if __name__ == "__main__":
    unittest.main()
