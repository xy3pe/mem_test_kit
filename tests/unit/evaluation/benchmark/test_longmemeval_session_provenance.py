import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.benchmark.longmemeval_adapter import LongMemEvalDataset


class LongMemEvalSessionProvenanceTests(unittest.TestCase):
    def test_seed_records_source_and_answer_sessions(self) -> None:
        sample = {
            "question_id": "q1",
            "question_type": "multi-session",
            "question": "Where did the user work?",
            "answer": "Example Corp",
            "question_date": "2023/05/20 (Sat) 10:30",
            "haystack_session_ids": ["s1", "s2"],
            "haystack_dates": [
                "2023/05/01 (Mon) 09:00",
                "2023/05/02 (Tue) 09:00",
            ],
            "haystack_sessions": [
                [{"role": "user", "content": "distractor"}],
                [{"role": "user", "content": "answer", "has_answer": True}],
            ],
            "answer_session_ids": ["s2"],
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "longmemeval.json"
            path.write_text(json.dumps([sample]), encoding="utf-8")
            dataset = LongMemEvalDataset(
                str(path),
                granularity="session",
            )

        seeds = {seed.key: seed for seed in dataset.seeds()}
        distractor = seeds["q1/s1"]
        answer = seeds["q1/s2"]
        self.assertEqual(distractor.source_session_id, "s1")
        self.assertEqual(answer.source_session_id, "s2")
        self.assertEqual(distractor.answer_session_ids, ("s2",))
        self.assertEqual(answer.answer_session_ids, ("s2",))
        self.assertEqual(answer.question_type, "multi-session")
        self.assertEqual(
            dataset.queries()[0].metadata["answer_session_ids"],
            "s2",
        )

    def test_duplicate_haystack_session_ids_get_stable_occurrence_keys(self) -> None:
        sample = {
            "question_id": "q1",
            "question_type": "single-session-user",
            "question": "What happened?",
            "answer": "two things",
            "question_date": "2023/05/20 (Sat) 10:30",
            "haystack_session_ids": ["dup", "dup"],
            "haystack_dates": [
                "2023/05/01 (Mon) 09:00",
                "2023/05/02 (Tue) 09:00",
            ],
            "haystack_sessions": [
                [{"role": "user", "content": "first"}],
                [{"role": "user", "content": "second"}],
            ],
            "answer_session_ids": ["dup"],
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "longmemeval.json"
            path.write_text(json.dumps([sample]), encoding="utf-8")
            dataset = LongMemEvalDataset(str(path), granularity="turn")

        seeds = {seed.key: seed for seed in dataset.seeds()}
        self.assertEqual(set(seeds), {"q1/dup@1#0", "q1/dup@2#0"})
        self.assertEqual(
            {seed.source_session_id for seed in seeds.values()},
            {"dup"},
        )
        self.assertEqual(
            dataset.queries()[0].relevant_keys,
            {"q1/dup@1#0", "q1/dup@2#0"},
        )


if __name__ == "__main__":
    unittest.main()
