import csv
import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.benchmark.personamem_source import PersonaMemSource
from template.evaluation.benchmark.source import SourceSelectionRequest
from template.evaluation.contracts.benchmark import TaskFamily
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)


FIELDS = [
    "persona_id",
    "chat_history_32k_link",
    "chat_history_128k_link",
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
]


class PersonaMemSourceTests(unittest.TestCase):
    def _fixture(self, directory):
        root = Path(directory)
        (root / "benchmark/text").mkdir(parents=True)
        rel32 = "data/chat_history_32k/persona1.json"
        rel128 = "data/chat_history_128k/persona1.json"
        for rel in (rel32, rel128):
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(
                    {
                        "metadata": {"persona_id": 1, "total_messages": 2},
                        "chat_history": [
                            {"role": "system", "content": "persona profile"},
                            {"role": "user", "content": "I like tea."},
                            {"role": "assistant", "content": ""},
                        ],
                    }
                ),
                encoding="utf-8",
            )
        rows = [
            {
                "persona_id": "1",
                "chat_history_32k_link": rel32,
                "chat_history_128k_link": rel128,
                "user_query": "{'role': 'user', 'content': 'What drink?'}",
                "correct_answer": "tea",
                "incorrect_answers": '["coffee", "juice", "water"]',
                "pref_type": "neutral_preferences",
                "who": "self",
                "updated": "False",
                "sensitive_info": "False",
                "conversation_scenario": "chat_message",
                "topic_query": "Food",
                "preference": "Likes tea",
                "prev_pref": "",
            },
            {
                "persona_id": "1",
                "chat_history_32k_link": rel32,
                "chat_history_128k_link": rel128,
                "user_query": "{'role': 'user', 'content': 'Help with a form'}",
                "correct_answer": "use the masked value",
                "incorrect_answers": '["share it", "omit it", "guess it"]',
                "pref_type": "sensitive_info",
                "who": "self",
                "updated": "False",
                "sensitive_info": "True",
                "conversation_scenario": "personal_email",
                "topic_query": "Home",
                "preference": "SSN",
                "prev_pref": "",
            },
        ]
        with (root / "benchmark/text/benchmark.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        return root

    def test_precedence_profile_policy_and_context_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._fixture(directory)
            source = PersonaMemSource(source_version="d29d91d", dataset_root=root)
            bundle = source.materialize(
                SourceSelectionRequest(
                    "32k",
                    {"preference_personalization": 1, "sensitive_protection": 1},
                    "smoke",
                    {
                        "evaluation_profile": "personamem-v2-official-mcq",
                        "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
                        "profile_policy": "dialogue_only",
                    },
                )
            )
            self.assertEqual(bundle.context_profile.profile_id, "32k")
            self.assertEqual(len(bundle.histories[0].events), 1)
            self.assertEqual(bundle.histories[0].events[0].role, "user")
            self.assertEqual(
                {query.canonical_family for query in bundle.queries},
                {TaskFamily.PREFERENCE_PERSONALIZATION, TaskFamily.SENSITIVE_PROTECTION},
            )
            self.assertTrue(
                all(query.evaluation.answer_options for query in bundle.queries)
            )
            self.assertTrue(
                all(
                    query.evaluation.qa_prompt_profile_id
                    == DAILY_NATIVE_PROFILE_ID
                    for query in bundle.queries
                )
            )

    def test_missing_prompt_profile_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._fixture(directory)
            source = PersonaMemSource(source_version="fixture", dataset_root=root)
            with self.assertRaisesRegex(ValueError, "qa_prompt_profile"):
                source.materialize(
                    SourceSelectionRequest(
                        "32k",
                        {"preference_personalization": 1},
                        "smoke",
                        {
                            "evaluation_profile": "personamem-v2-official-mcq",
                            "profile_policy": "official_system_profile",
                        },
                    )
                )


if __name__ == "__main__":
    unittest.main()
