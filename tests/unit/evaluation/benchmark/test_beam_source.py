import unittest

from template.evaluation.benchmark.beam_source import BEAMSource
from template.evaluation.benchmark.source import SourceSelectionRequest
from template.evaluation.contracts.benchmark import TaskFamily


def beam_row(conversation_id, ability="event_ordering"):
    probes = {
        ability: [
            {
                "question": "What happened first?",
                "answer": "first",
                "difficulty": "easy",
                "source_chat_ids": [1],
                "bullet_points_covered": 3,
            }
        ]
    }
    return {
        "conversation_id": conversation_id,
        "probing_questions": repr(probes),
        "chat": [
            [
                {"id": 1, "role": "user", "content": "first", "index": "1"},
                {"id": 2, "role": "assistant", "content": "second", "index": "2"},
            ]
        ],
    }


class BEAMSourceTests(unittest.TestCase):
    def test_python_literal_profile_and_evidence_mapping(self):
        source = BEAMSource(
            source_version="b2da22e",
            rows_by_profile={"100k": [beam_row("1")], "10m": [beam_row("2")]},
        )
        bundle = source.materialize(
            SourceSelectionRequest(
                "100k",
                {"temporal_reasoning": 1},
                "smoke",
                {"evaluation_profile": "beam-b2da22e-official-rubric"},
            )
        )
        self.assertEqual(bundle.context_profile.profile_id, "100k")
        self.assertEqual(bundle.queries[0].canonical_family, TaskFamily.TEMPORAL_REASONING)
        self.assertEqual(bundle.queries[0].evidence_event_ids, ("beam:100k:1:s0:m1",))
        self.assertEqual(
            bundle.queries[0].evaluation.metadata["bullet_points_covered"],
            3,
        )
        self.assertEqual(bundle.histories[0].context_profile_id, "100k")


if __name__ == "__main__":
    unittest.main()
