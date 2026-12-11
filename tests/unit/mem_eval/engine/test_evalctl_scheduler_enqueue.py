"""Unit tests for ``mem_eval.engine.workers.evalctl_ops.sample_payload_hashes``."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mem_eval.engine.workers.evalctl_ops import sample_payload_hashes

_SYNTHETIC_LONGMEMEVAL = [
    {
        "question_id": "q-sample-0",
        "question_type": "single-session-user",
        "question": "Which city did I visit in March?",
        "answer": "Kyoto",
        "question_date": "2024/04/01 (Mon) 10:00",
        "answer_session_ids": ["sess-0"],
        "haystack_session_ids": ["sess-0"],
        "haystack_dates": ["2024/03/10 (Sun) 09:00"],
        "haystack_sessions": [
            [
                {"role": "user", "content": "I visited Kyoto last weekend.", "has_answer": True},
                {"role": "assistant", "content": "That sounds wonderful!"},
            ]
        ],
    },
    {
        "question_id": "q-sample-1",
        "question_type": "single-session-user",
        "question": "What instrument am I learning?",
        "answer": "Cello",
        "question_date": "2024/04/02 (Tue) 11:00",
        "answer_session_ids": ["sess-1"],
        "haystack_session_ids": ["sess-1"],
        "haystack_dates": ["2024/03/15 (Fri) 18:00"],
        "haystack_sessions": [
            [
                {"role": "user", "content": "I started taking cello lessons.", "has_answer": True},
                {"role": "assistant", "content": "Enjoy learning the cello!"},
            ]
        ],
    },
]


class SchedulerPayloadHashTests(unittest.TestCase):
    def test_multiple_sample_enqueue_hashes_each_sample_payload(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            dataset_path = Path(directory) / "longmemeval_fixture.json"
            dataset_path.write_text(
                json.dumps(_SYNTHETIC_LONGMEMEVAL),
                encoding="utf-8",
            )
            hashes = sample_payload_hashes(
                str(dataset_path),
                (0, 1),
                "nightly-test",
            )
            repeated = sample_payload_hashes(
                str(dataset_path),
                (0, 1),
                "nightly-test",
            )

        self.assertEqual(set(hashes), {0, 1})
        self.assertNotEqual(hashes[0], hashes[1])
        self.assertEqual(hashes, repeated)
        self.assertTrue(all(len(value) == 64 for value in hashes.values()))


if __name__ == "__main__":
    unittest.main()
