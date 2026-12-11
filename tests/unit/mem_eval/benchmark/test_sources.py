"""Unit tests for BEAM, LoCoMo, PersonaMem, LongMemEval, DailyV1Catalog, and JsonlDataset."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pytest

from mem_eval.benchmark.adapters.locomo import LoCoMoDataset
from mem_eval.benchmark.adapters.longmemeval import LongMemEvalDataset
from mem_eval.benchmark.registry import SourceSelectionRequest
from mem_eval.benchmark.selection import selection_fingerprint
from mem_eval.benchmark.sources.beam import BEAMSource
from mem_eval.benchmark.sources.daily_v1_catalog import (
    CATALOG_EXTENDED_SOURCES,
    DailyV1CatalogSource,
)
from mem_eval.benchmark.sources.jsonl_dataset import JsonlDataset
from mem_eval.benchmark.sources.locomo_refined import LoCoMoRefinedSource
from mem_eval.benchmark.sources.longmemeval import LongMemEvalSource
from mem_eval.benchmark.sources.personamem import PersonaMemSource
from mem_eval.common.contracts.benchmark import ResponseContract, TaskFamily
from mem_eval.common.contracts.qa_prompt_profiles import DAILY_NATIVE_PROFILE_ID
from mem_eval.common.contracts.serialization import canonical_sha256

_LME_FIXTURE = Path("tests/e2e/smoke/longmemeval_mini.json")
_PERSONA_FIELDS = [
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


def _beam_row(conversation_id: str, ability: str = "event_ordering") -> dict[str, Any]:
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


def test_beam_source_materializes_and_fails_closed() -> None:
    source = BEAMSource(
        source_version="b2da22e",
        rows_by_profile={"100k": [_beam_row("1")], "10m": [_beam_row("2")]},
    )
    bundle = source.materialize(
        SourceSelectionRequest(
            "100k",
            {"temporal_reasoning": 1},
            "smoke",
            {
                "evaluation_profile": "beam-b2da22e-official-rubric",
                "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
            },
        )
    )
    assert bundle.context_profile.profile_id == "100k"
    assert bundle.queries[0].canonical_family == TaskFamily.TEMPORAL_REASONING
    assert bundle.queries[0].evidence_event_ids == ("beam:100k:1:s0:m1",)
    assert bundle.queries[0].evaluation.metadata["bullet_points_covered"] == 3
    assert bundle.queries[0].evaluation.qa_prompt_profile_id == DAILY_NATIVE_PROFILE_ID

    with pytest.raises(ValueError, match="qa_prompt_profile"):
        source.materialize(
            SourceSelectionRequest(
                "100k",
                {"temporal_reasoning": 1},
                "smoke",
                {"evaluation_profile": "beam-b2da22e-official-rubric"},
            )
        )


def test_locomo_refined_source_materializes_and_validates_dates(tmp_path: Path) -> None:
    conversations = tmp_path / "conversations.jsonl"
    questions = tmp_path / "questions.jsonl"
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
                "evidence": ["D1:1; D1:1", "D1:1 D1:1"],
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
    req = SourceSelectionRequest(
        "full",
        {"single_fact_recall": 1},
        "smoke",
        {
            "evaluation_profile": "locomo-refined-v1.0.0",
            "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
        },
    )
    bundle = source.materialize(req)
    assert bundle.histories[0].events[0].event_id == "D1:1"
    assert bundle.histories[0].events[0].timestamp == "2023-05-08T13:56:00"
    assert bundle.queries[0].question_time == "May 08, 2023"
    assert bundle.queries[0].evidence_event_ids == ("D1:1",)
    assert bundle.queries[0].metadata["evidence_message_count"] == 1

    conversations.write_text(
        conversations.read_text(encoding="utf-8").replace("1:56 pm on 8 May, 2023", "today"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="date_time must match"):
        source.materialize(req)

    with pytest.raises(ValueError, match="qa_prompt_profile"):
        source.materialize(
            SourceSelectionRequest(
                "full",
                {"single_fact_recall": 1},
                "smoke",
                {"evaluation_profile": "locomo-refined-v1.0.0"},
            )
        )


def test_personamem_source_precedence_and_profile_policy(tmp_path: Path) -> None:
    (tmp_path / "benchmark/text").mkdir(parents=True)
    rel32 = "data/chat_history_32k/persona1.json"
    rel128 = "data/chat_history_128k/persona1.json"
    for rel in (rel32, rel128):
        target = tmp_path / rel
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
    with (tmp_path / "benchmark/text/benchmark.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_PERSONA_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    source = PersonaMemSource(source_version="d29d91d", dataset_root=tmp_path)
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
    assert len(bundle.histories[0].events) == 1
    assert bundle.histories[0].events[0].role == "user"
    assert {q.canonical_family for q in bundle.queries} == {
        TaskFamily.PREFERENCE_PERSONALIZATION,
        TaskFamily.SENSITIVE_PROTECTION,
    }
    assert all(q.evaluation.answer_options for q in bundle.queries)


def test_longmemeval_source_profiles_and_session_provenance(tmp_path: Path) -> None:
    dataset = LongMemEvalDataset(path=str(_LME_FIXTURE), top_k=200, answer_cutoff=50)
    source = LongMemEvalSource(
        source_version="fixture-v1",
        datasets={"longmemeval_s": dataset, "longmemeval_m": dataset},
    )
    req_s = SourceSelectionRequest(
        "longmemeval_s",
        {"single_fact_recall": 1, "abstention": 1},
        "campaign-1",
        {
            "evaluation_profile": "longmemeval-cleaned-2025-09",
            "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
        },
    )
    bundle_s = source.materialize(req_s)
    assert bundle_s == source.materialize(req_s)
    by_q = {q.query_id: q for q in bundle_s.queries}
    assert by_q["lme_0"].canonical_family == TaskFamily.SINGLE_FACT_RECALL
    assert by_q["lme_1_abs"].canonical_family == TaskFamily.ABSTENTION
    assert by_q["lme_1_abs"].response_contract == ResponseContract.ABSTENTION

    req_m = SourceSelectionRequest(
        "longmemeval_m",
        {"single_fact_recall": 1},
        "campaign-1",
        req_s.options,
    )
    bundle_m = source.materialize(req_m)
    bundle_s1 = source.materialize(
        SourceSelectionRequest(
            "longmemeval_s", {"single_fact_recall": 1}, "campaign-1", req_s.options
        )
    )
    assert canonical_sha256(bundle_s1) != canonical_sha256(bundle_m)
    assert selection_fingerprint(bundle_s1, "b" * 64) != selection_fingerprint(bundle_m, "b" * 64)

    dup_sample = [
        {
            "question_id": "q1",
            "question_type": "single-session-user",
            "question": "What happened?",
            "answer": "two things",
            "question_date": "2023/05/20 (Sat) 10:30",
            "haystack_session_ids": ["dup", "dup"],
            "haystack_dates": ["2023/05/01 (Mon) 09:00", "2023/05/02 (Tue) 09:00"],
            "haystack_sessions": [
                [{"role": "user", "content": "first"}],
                [{"role": "user", "content": "second"}],
            ],
            "answer_session_ids": ["dup"],
        }
    ]
    dup_path = tmp_path / "dup.json"
    dup_path.write_text(json.dumps(dup_sample), encoding="utf-8")
    dup_ds = LongMemEvalDataset(str(dup_path), granularity="turn")
    seeds = {seed.key: seed for seed in dup_ds.seeds()}
    assert set(seeds) == {"q1/dup@1#0", "q1/dup@2#0"}
    assert dup_ds.queries()[0].relevant_keys == {"q1/dup@1#0", "q1/dup@2#0"}


def test_daily_v1_catalog_and_jsonl_and_locomo_adapters(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog"
    (catalog / "histories").mkdir(parents=True)
    hist_rel = "histories/h1.json"
    (catalog / hist_rel).write_text(
        json.dumps(
            {
                "dataset_id": "halumem",
                "events": [
                    {
                        "event_id": "e1",
                        "turn_id": "0",
                        "session_id": "s1",
                        "role": "user",
                        "content": "hi",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with (catalog / "daily-v1-histories.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["source_id", "history_id", "history_artifact_path"])
        w.writeheader()
        w.writerow({"source_id": "halumem", "history_id": "h1", "history_artifact_path": hist_rel})
    with (catalog / "daily-v1-queries.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["source_id", "query_key"])
        w.writeheader()
        w.writerow({"source_id": "halumem", "query_key": "halumem:q1"})
    (catalog / "daily-v1-query-details.jsonl").write_text(
        json.dumps(
            {
                "query_key": "halumem:q1",
                "query": {
                    "query_id": "q1",
                    "history_id": "h1",
                    "question": "Who?",
                    "canonical_family": "single_fact_recall",
                    "raw_family": "fact",
                    "response_contract": "open_ended",
                    "evaluation": {
                        "profile_id": "halumem-qa-three-way-v1",
                        "qa_prompt_profile_id": "halumem-qa-v1",
                        "reference_answers": ["Alice"],
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert "halumem" in CATALOG_EXTENDED_SOURCES
    src = DailyV1CatalogSource(source_id="halumem", catalog_root=catalog)
    bundle = src.materialize(
        SourceSelectionRequest("medium_prefix", {"single_fact_recall": 1}, "s1")
    )
    assert len(bundle.histories) == 1
    assert bundle.queries[0].query_id == "q1"

    jsonl_path = tmp_path / "mini.jsonl"
    jsonl_path.write_text(
        '# comment\n{"type":"seed","key":"k1","content":"tea"}\n'
        '{"type":"query","query_id":"q1","text":"drink?","relevant_keys":["k1"]}\n',
        encoding="utf-8",
    )
    jds = JsonlDataset(str(jsonl_path))
    assert len(jds.seeds()) == 1
    assert jds.queries()[0].relevant_keys == {"k1"}

    locomo_path = tmp_path / "locomo.json"
    locomo_path.write_text(
        json.dumps(
            [
                {
                    "conversation": {
                        "session_1": [{"speaker": "A", "text": "hello"}],
                        "session_1_date_time": "1:56 pm on 8 May, 2023",
                    },
                    "qa": [
                        {"question": "q?", "answer": "a", "category": 1, "evidence": ["D1:1"]},
                        {"question": "adv?", "answer": "x", "category": 5, "evidence": []},
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    lds = LoCoMoDataset(str(locomo_path))
    assert len(lds.seeds()) == 1
    assert len(lds.queries()) == 1
