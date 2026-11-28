import csv
import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.benchmark.beam_source import BEAMSource
from template.evaluation.benchmark.locomo_refined_source import LoCoMoRefinedSource
from template.evaluation.benchmark.longmemeval_adapter import LongMemEvalDataset
from template.evaluation.benchmark.longmemeval_source import LongMemEvalSource
from template.evaluation.benchmark.personamem_source import PersonaMemSource
from template.evaluation.benchmark.source import SourceSelectionRequest
from template.evaluation.model_access.task_protocols import (
    DEFAULT_TASK_PROTOCOL_RESOLVER,
)
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)


def _selected_query(bundle):
    return bundle.queries[0]


class SourceProtocolParityTests(unittest.TestCase):
    def test_longmemeval_build_and_protocol_keep_gold_out_of_answer(self):
        dataset = LongMemEvalDataset(
            path="template/evaluation/smoke_test/longmemeval_mini.json",
            top_k=200,
            answer_cutoff=50,
        )
        source = LongMemEvalSource(
            source_version="fixture-v1",
            datasets={"longmemeval_s": dataset},
        )
        bundle = source.materialize(
            SourceSelectionRequest(
                "longmemeval_s",
                {"single_fact_recall": 1},
                "parity",
                {
                    "evaluation_profile": "longmemeval-cleaned-2025-09",
                    "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
                },
            )
        )
        query = _selected_query(bundle)
        self.assertEqual(
            query.evaluation.profile_id,
            "longmemeval-cleaned-2025-09",
        )
        protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
            query,
            source_id="longmemeval",
        )
        self.assertEqual(binding.resolved_protocol, "longmemeval.cleaned-2025-09.v2")
        answer_prompt = protocol.build_answer_input(
            query,
            ["retrieved context sentinel"],
        ).prompt.messages[0].content
        self.assertNotIn(query.evaluation.primary_reference_answer, answer_prompt)
        judge_prompt = protocol.build_judge_plan(
            query,
            protocol.parse_answer("a golden retriever"),
        ).requests[0].prompt.messages[0].content
        self.assertNotIn("retrieved context sentinel", judge_prompt)
        self.assertTrue(
            all(
                query.evaluation.primary_reference_answer
                not in event.metadata.values()
                for event in bundle.histories[0].events
            )
        )

    def test_locomo_standardizes_time_and_judges_each_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            conversations = root / "conversations.jsonl"
            questions = root / "questions.jsonl"
            conversations.write_text(
                json.dumps(
                    {
                        "sample_id": "conv-1",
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
                        "answer": ["tea", "green tea"],
                        "category": "4",
                        "evidence": ["D1:1"],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            source = LoCoMoRefinedSource(
                source_version="fixture-v1",
                questions_path=questions,
                conversations_path=conversations,
            )
            bundle = source.materialize(
                SourceSelectionRequest(
                    "full",
                    {"single_fact_recall": 1},
                    "parity",
                    {
                        "evaluation_profile": "locomo-refined-v1.0.0",
                        "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
                    },
                )
            )
            query = _selected_query(bundle)
            protocol, _binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
                query,
                source_id="locomo_refined",
            )
            self.assertEqual(
                bundle.histories[0].events[0].timestamp,
                "2023-05-08T13:56:00",
            )
            self.assertEqual(
                query.evaluation.reference_answers,
                ("tea", "green tea"),
            )
            self.assertEqual(
                len(protocol.build_judge_plan(
                    query,
                    protocol.parse_answer("tea"),
                ).requests),
                2,
            )

    def test_personamem_official_mcq_is_deterministic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "benchmark/text").mkdir(parents=True)
            history = root / "data/persona.json"
            history.parent.mkdir(parents=True)
            history.write_text(
                json.dumps(
                    {
                        "chat_history": [
                            {"role": "system", "content": "persona profile"},
                            {"role": "user", "content": "I like tea."},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            fields = (
                "persona_id",
                "chat_history_32k_link",
                "user_query",
                "correct_answer",
                "incorrect_answers",
                "pref_type",
                "who",
                "updated",
                "sensitive_info",
                "conversation_scenario",
                "topic_query",
                "preference",
                "prev_pref",
            )
            with (root / "benchmark/text/benchmark.csv").open(
                "w", newline="", encoding="utf-8"
            ) as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                writer.writerow(
                    {
                        "persona_id": "1",
                        "chat_history_32k_link": "data/persona.json",
                        "user_query": "{'role': 'user', 'content': 'What drink?'}",
                        "correct_answer": "tea",
                        "incorrect_answers": '["coffee", "juice", "water"]',
                        "pref_type": "neutral_preferences",
                        "who": "self",
                        "updated": "False",
                        "sensitive_info": "False",
                        "conversation_scenario": "chat_message",
                        "topic_query": "Food",
                        "preference": "likes tea",
                        "prev_pref": "",
                    }
                )
            source = PersonaMemSource(
                source_version="fixture-v1",
                dataset_root=root,
            )
            bundle = source.materialize(
                SourceSelectionRequest(
                    "32k",
                    {"preference_personalization": 1},
                    "parity",
                    {
                        "evaluation_profile": "personamem-v2-official-mcq",
                        "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
                        "profile_policy": "official_system_profile",
                    },
                )
            )
            query = _selected_query(bundle)
            protocol, _binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
                query,
                source_id="personamem",
            )
            plan = protocol.build_judge_plan(
                query,
                protocol.parse_answer("Final Answer: A"),
            )
            self.assertTrue(
                any(event.role == "system" for event in bundle.histories[0].events)
            )
            self.assertEqual(len(query.evaluation.answer_options), 4)
            self.assertEqual(plan.mode, "deterministic")
            self.assertEqual(plan.requests, ())

    def test_beam_rubric_and_event_ordering_are_exposed_to_protocol(self):
        probe = {
            "question": "What happened first?",
            "answer": "first",
            "rubric": ["first", "second"],
            "source_chat_ids": [1, 2],
        }
        source = BEAMSource(
            source_version="fixture-v1",
            rows_by_profile={
                "100k": [
                    {
                        "conversation_id": "1",
                        "probing_questions": repr({"event_ordering": [probe]}),
                        "chat": [
                            [
                                {"id": 1, "role": "user", "content": "first"},
                                {"id": 2, "role": "assistant", "content": "second"},
                            ]
                        ],
                    }
                ]
            },
        )
        bundle = source.materialize(
            SourceSelectionRequest(
                "100k",
                {"temporal_reasoning": 1},
                "parity",
                {
                    "evaluation_profile": "beam-b2da22e-official-rubric",
                    "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
                },
            )
        )
        query = _selected_query(bundle)
        protocol, _binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
            query,
            source_id="beam",
        )
        answer = protocol.parse_answer("first\nsecond")
        plan = protocol.build_judge_plan(query, answer)
        self.assertEqual(query.evaluation.rubric_items, ("first", "second"))
        self.assertEqual(len(plan.requests), 6)
        self.assertEqual(plan.metadata["rubric_count"], 2)


if __name__ == "__main__":
    unittest.main()
