import unittest
from pathlib import Path

from template.evaluation.scripts import evalctl


_ROOT = Path(__file__).resolve().parents[4]
_SAMPLE60 = (
    _ROOT
    / "template/evaluation/benchmark/data/longmemeval_s_cleaned_sample60.json"
)


class SchedulerPayloadHashTests(unittest.TestCase):
    def test_multiple_sample_enqueue_hashes_each_sample_payload(self) -> None:
        hashes = evalctl._sample_payload_hashes(
            str(_SAMPLE60),
            (0, 1),
            "nightly-test",
        )

        self.assertEqual(set(hashes), {0, 1})
        self.assertNotEqual(hashes[0], hashes[1])
        self.assertTrue(all(len(value) == 64 for value in hashes.values()))


if __name__ == "__main__":
    unittest.main()
