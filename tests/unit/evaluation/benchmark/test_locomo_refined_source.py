import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.benchmark.locomo_refined_source import LoCoMoRefinedSource
from template.evaluation.benchmark.source import SourceSelectionRequest
from template.evaluation.contracts.benchmark import TaskFamily


class LoCoMoRefinedSourceTests(unittest.TestCase):
    def test_materializes_history_evidence_and_full_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            conversations = root / "conversations.jsonl"
            questions = root / "questions.jsonl"
            conversations.write_text(
                json.dumps(
                    {
                        "sample_id": "conv-1",
                        "speaker_a": "A",
                        "speaker_b": "B",
                        "session_count": 1,
                        "sessions": [
                            {
                                "session_index": 1,
                                "date_time": "1:56 pm on 8 May, 2023",
                                "messages": [
                                    {
                                        "dia_id": "D1:1",
                                        "speaker": "A",
                                        "role": "user",
                                        "text": "I like tea.",
                                        "images": [],
                                        "blip_caption": "",
                                        "has_multimodal_context": False,
                                    }
                                ],
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            questions.write_text(
                json.dumps(
                    {
                        "qa_id": "conv-1#q0",
                        "sample_id": "conv-1",
                        "question": "What does A like?",
                        "answer": ["tea"],
                        "category": "4",
                        "evidence": ["D1:1", "D1:1"],
                        "is_multi_modality": False,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            source = LoCoMoRefinedSource(
                source_version="8870911",
                questions_path=questions,
                conversations_path=conversations,
            )
            bundle = source.materialize(
                SourceSelectionRequest(
                    "full",
                    {"single_fact_recall": 1},
                    "smoke",
                    {"evaluation_profile": "locomo-refined-v1.0.0"},
                )
            )
            self.assertEqual(bundle.context_profile.profile_id, "full")
            self.assertEqual(bundle.histories[0].events[0].event_id, "D1:1")
            self.assertEqual(bundle.queries[0].canonical_family, TaskFamily.SINGLE_FACT_RECALL)
            self.assertEqual(bundle.queries[0].evidence_event_ids, ("D1:1",))
            self.assertEqual(
                bundle.queries[0].evaluation.reference_answers,
                ("tea",),
            )
            self.assertEqual(bundle.queries[0].question_time, "May 08, 2023")
            self.assertEqual(
                bundle.histories[0].events[0].timestamp,
                "2023-05-08T13:56:00",
            )
            conversations.write_text(
                conversations.read_text(encoding="utf-8").replace(
                    "1:56 pm on 8 May, 2023",
                    "today",
                ),
                encoding="utf-8",
            )
            invalid_source = LoCoMoRefinedSource(
                source_version="8870911",
                questions_path=questions,
                conversations_path=conversations,
            )
            with self.assertRaisesRegex(ValueError, "date_time must match"):
                invalid_source.materialize(
                    SourceSelectionRequest(
                        "full",
                        {"single_fact_recall": 1},
                        "smoke",
                        {"evaluation_profile": "locomo-refined-v1.0.0"},
                    )
                )


if __name__ == "__main__":
    unittest.main()
