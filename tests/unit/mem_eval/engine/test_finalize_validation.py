from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mem_eval.engine.finalize import verify as finalize_verify
from mem_eval.engine.finalize.verify import validate_sample_attempt


class ReasoningEffortValidationTests(unittest.TestCase):
    def test_accepts_explicitly_disabled_reasoning(self) -> None:
        protocol = {
            "answer_reasoning_effort": None,
            "judge_reasoning_effort": None,
        }
        rows = [
            {"category": "answer", "reasoning_effort": None},
            {"category": "judge", "reasoning_effort": None},
        ]
        # pylint: disable=protected-access
        self.assertTrue(finalize_verify._reasoning_effort_matches(protocol, rows))
        self.assertTrue(
            finalize_verify._reasoning_effort_configuration_valid(
                protocol, "answer_reasoning_effort"
            )
        )
        self.assertTrue(
            finalize_verify._reasoning_effort_configuration_valid(
                protocol, "judge_reasoning_effort"
            )
        )
        # pylint: enable=protected-access

    def test_matches_configured_low_effort_for_each_stage(self) -> None:
        protocol = {
            "answer_reasoning_effort": "low",
            "judge_reasoning_effort": "low",
        }
        rows = [
            {"category": "answer", "reasoning_effort": "low"},
            {"category": "judge", "reasoning_effort": "low"},
        ]

        # pylint: disable=protected-access
        self.assertTrue(finalize_verify._reasoning_effort_matches(protocol, rows))
        # pylint: enable=protected-access

    def test_rejects_stage_mismatch_and_missing_configuration(self) -> None:
        rows = [
            {"category": "answer", "reasoning_effort": "high"},
            {"category": "judge", "reasoning_effort": "low"},
        ]

        # pylint: disable=protected-access
        self.assertFalse(
            finalize_verify._reasoning_effort_matches(
                {
                    "answer_reasoning_effort": "low",
                    "judge_reasoning_effort": "low",
                },
                rows,
            )
        )
        self.assertFalse(
            finalize_verify._reasoning_effort_matches(
                {
                    "answer_reasoning_effort": "",
                    "judge_reasoning_effort": "low",
                },
                rows,
            )
        )
        # pylint: enable=protected-access

    def test_low_effort_attempt_passes_full_validation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            attempt = Path(raw)
            (attempt / "attempt_manifest.json").write_text("{}", encoding="utf-8")
            (attempt / "api_audit.jsonl").write_text("", encoding="utf-8")
            files = {}
            for index in range(6):
                relative = f"artifact-{index}.json"
                (attempt / relative).write_text("{}", encoding="utf-8")
                files[relative] = {"sha256": "digest"}

            temporal = {
                "context_count": 1,
                "context_dates": ["2026-01-01"],
                "context_message_dates": ["2026-01-01"],
                "context_event_dates": ["2026-01-01"],
                "context_retrieval_ranks": [1],
                "context_order": "rrf_retrieval_order_after_cutoff",
                "context_contents": ["context"],
                "context_chars": 7,
                "model_answer": "answer",
                "judge_parsed": True,
            }
            result = {
                "dataset": "longmemeval",
                "n_queries": 1,
                "cases": [
                    {
                        "memory_retrieval_e2e_wall_ms": 2.0,
                        "storage_recall_wall_ms": 1.0,
                    }
                ],
                "metrics": {
                    "memory_retrieval_e2e_wall_ms.avg": {"value": 2.0},
                    "storage_recall_wall_ms.avg": {"value": 1.0},
                },
                "qa_records": [
                    {
                        **temporal,
                        "cutoffs": {
                            "10": dict(temporal),
                            "20": dict(temporal),
                            "50": dict(temporal),
                        },
                    }
                ],
                "evaluation_protocol": {
                    "version": "0804",
                    "context_mode": "full_haystack",
                    "granularity": "dialogue_turn",
                    "dialogue_turn_max_chars": 4096,
                    "oversized_dialogue_turn": "sentence_fallback",
                    "extraction_fidelity_mode": False,
                    "chunk_size": 1024,
                    "recall_top_k": 200,
                    "answer_cutoffs": [50, 10, 20],
                    "infer": True,
                    "raw_fallback": False,
                    "raw_always": False,
                    "answer_prompt_profile": "mem0_longmemeval",
                    "answer_prompt_sha256": (
                        "59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf"
                    ),
                    "answer_temperature": 0.0,
                    "judge_max_tokens": 4096,
                    "judge_prompt_profile": "mem0_longmemeval",
                    "artifact_schema": "longmemeval_lossless_evidence_v1",
                    "llm_token_limit_enabled": False,
                    "answer_reasoning_effort": "low",
                    "judge_reasoning_effort": "low",
                    "model_access_stage_contract": "explicit_v1",
                },
            }
            reads = {
                "result.json": result,
                "attempt_manifest.json": {"query_id": "q", "files": files},
                "pre_dedup_candidates.json": {
                    "candidate_count": 1,
                    "memory_unit_count": 1,
                    "calls": [{}],
                },
                "persisted_memory_units.json": {
                    "count": 1,
                    "memory_units": [{}],
                },
                "retrieval_audit.json": {
                    "queries": [
                        {
                            "observation": {
                                "storage_recall_call_count": 1,
                                "storage_recall_wall_ms": 1.0,
                                "public_wall_ms": 2.0,
                            }
                        }
                    ]
                },
                "artifact_manifest.json": {"storage_recall_call_count": 1},
            }
            rows = [
                {
                    "status": "success",
                    "category": category,
                    "correlation_id": f"{category}-{index}",
                    "empty_response": False,
                    "max_tokens": None,
                    "reasoning_effort": "low",
                }
                for category in ("answer", "judge")
                for index in range(3)
            ]
            (attempt / "api_audit.jsonl").write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n",
                encoding="utf-8",
            )

            with (
                patch(
                    "mem_eval.engine.finalize.verify._read_json",
                    side_effect=lambda path: reads[Path(path).name],
                ),
                patch(
                    "mem_eval.engine.finalize.verify.sha256_file",
                    return_value="digest",
                ),
            ):
                validation = validate_sample_attempt(attempt / "result.json", attempt)
            self.assertEqual(validation.attempt_dir, attempt)


if __name__ == "__main__":
    unittest.main()
