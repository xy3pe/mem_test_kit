from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.control.dedup_feasibility import (
    analyze_dedup_feasibility,
    normalize_dedup_request,
)
from template.evaluation.scripts.dedup_cache_feasibility import main


def _canonical_sha256(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _request(
    *,
    candidate_id: str,
    existing_id: str = "existing-a",
    content: str = "Alice likes green tea.",
    model: str = "dedup-model",
    similarity: str = "0.840",
) -> dict[str, object]:
    user_prompt = (
        "Candidates:\n"
        f"[{candidate_id}]: {content}\n"
        "Existing:\n"
        f"  e|{existing_id}|{similarity}: Alice likes tea.\n"
    )
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": "Return dedup decisions as JSON."},
            {"role": "user", "content": user_prompt},
        ],
        "reasoning_effort": "high",
        "temperature": 0.0,
        "max_tokens": 4096,
    }


def _single_request(
    *,
    candidate_id: str,
    existing_id: str = "existing-a",
    content: str = "Alice likes green tea.",
) -> dict[str, object]:
    user_prompt = (
        "Candidate memory to check:\n"
        f"[Memory ID: {candidate_id}]\n"
        f"Content: {content}\n"
        "Tier: working\n\n"
        "Existing similar memories:\n"
        f"[Memory ID: {existing_id}]\n"
        "Content: Alice likes tea.\n"
        "Tier: working\n"
        "Similarity: 0.840"
    )
    return {
        "model": "dedup-model",
        "messages": [
            {"role": "system", "content": "Return one dedup decision as JSON."},
            {"role": "user", "content": user_prompt},
        ],
        "reasoning_effort": "high",
        "temperature": 0.0,
        "max_tokens": 256,
    }


def _response(assistant_content: str) -> dict[str, object]:
    return {
        "choices": [
            {
                "message": {"content": assistant_content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    }


class DedupFeasibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.results = Path(self.temporary.name) / "results"
        self.results.mkdir()

    def write_jsonl(self, path: Path, rows: list[object | str]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                (row if isinstance(row, str) else json.dumps(row, ensure_ascii=False))
                + "\n"
                for row in rows
            ),
            encoding="utf-8",
        )

    def audit_row(
        self,
        *,
        run_id: str,
        stage: str,
        business_attempt_id: str,
        request: dict[str, object],
        assistant_content: str,
        response_body: str,
    ) -> dict[str, object]:
        return {
            "event": "model_call_attempt",
            "stage": stage,
            "category": stage,
            "status": "success",
            "http_status": 200,
            "protocol_issue": "",
            "run_id": run_id,
            "business_attempt_id": business_attempt_id,
            "logical_request_id": f"logical-{business_attempt_id}",
            "input_sha256": _canonical_sha256(request),
            "system_context_sha256": _canonical_sha256(request["messages"][:1]),
            "user_input_sha256": _canonical_sha256(request["messages"][1:]),
            "request_semantics_sha256": _canonical_sha256(
                {key: value for key, value in request.items() if key != "messages"}
            ),
            "response_body_sha256": hashlib.sha256(
                response_body.encode("utf-8")
            ).hexdigest(),
            "output_sha256": hashlib.sha256(
                assistant_content.encode("utf-8")
            ).hexdigest(),
        }

    def write_capture_attempt(
        self,
        run_id: str,
        sample: str,
        *,
        business_attempt_id: str,
        request: dict[str, object],
        assistant_content: str,
        stage: str = "dedup.batch",
        response_mutator=None,
        audit_mutator=None,
        capture_mutator=None,
    ) -> None:
        attempt = (
            self.results / run_id / "samples" / sample / "attempt1"
        )
        response = _response(assistant_content)
        if response_mutator is not None:
            response_mutator(response)
        response_body = json.dumps(response, ensure_ascii=False)
        audit = self.audit_row(
            run_id=run_id,
            stage=stage,
            business_attempt_id=business_attempt_id,
            request=request,
            assistant_content=assistant_content,
            response_body=response_body,
        )
        if audit_mutator is not None:
            audit_mutator(audit)
        capture = {
            "event": "model_io_capture",
            "stage": stage,
            "run_id": run_id,
            "business_attempt_id": business_attempt_id,
            "logical_request_id": f"logical-{business_attempt_id}",
            "request": request,
            "request_sha256": _canonical_sha256(request),
            "system_context_sha256": audit["system_context_sha256"],
            "user_input_sha256": audit["user_input_sha256"],
            "request_semantics_sha256": audit["request_semantics_sha256"],
            "http_status": 200,
            "response_body": response_body,
            "response_body_sha256": audit["response_body_sha256"],
            "assistant_content": assistant_content,
            "output_sha256": audit["output_sha256"],
            "usage": response["usage"],
            "finish_reason": "stop",
            "protocol_issue": "",
        }
        if capture_mutator is not None:
            capture_mutator(capture)
        self.write_jsonl(attempt / "api_audit.jsonl", [audit])
        self.write_jsonl(
            attempt / "diagnostics" / "model_io_capture.jsonl",
            [capture],
        )

    def test_raw_counts_do_not_treat_same_run_duplicates_as_cross_run_reuse(self) -> None:
        rows = {
            "run-1": ["key-a", "key-a", "key-b"],
            "run-2": ["key-a", "key-c", "key-c"],
        }
        for run_id, keys in rows.items():
            audit_rows = []
            for index, key in enumerate(keys):
                audit_rows.append(
                    {
                        "event": "model_call_attempt",
                        "stage": "dedup.batch",
                        "status": "success",
                        "http_status": 200,
                        "protocol_issue": "",
                        "input_sha256": key,
                        "system_context_sha256": "system",
                    }
                )
            self.write_jsonl(
                self.results / run_id / "samples" / "s001" / "attempt1" / "api_audit.jsonl",
                audit_rows,
            )

        report = analyze_dedup_feasibility(self.results)

        self.assertEqual(report["decision"], "blocked_pending_capture")
        self.assertEqual(report["raw"]["attempts"], 6)
        self.assertEqual(report["raw"]["unique_keys"], 3)
        self.assertEqual(report["raw"]["within_run_duplicate_attempts"], 2)
        self.assertEqual(report["raw"]["cross_run_reused_attempts"], 1)
        self.assertEqual(report["captures"]["rows"], 0)

    def test_valid_capture_normalizes_ids_and_reaches_shadow_go(self) -> None:
        self.write_capture_attempt(
            "run-1",
            "s001",
            business_attempt_id="attempt-1",
            request=_request(candidate_id="11" * 16, existing_id="aa" * 16),
            assistant_content=json.dumps(
                [{"candidate_id": "11" * 16, "decision": "update"}]
            ),
        )
        self.write_capture_attempt(
            "run-2",
            "s001",
            business_attempt_id="attempt-2",
            request=_request(candidate_id="22" * 16, existing_id="bb" * 16),
            assistant_content=json.dumps(
                [{"candidate_id": "22" * 16, "decision": "update"}]
            ),
        )

        report = analyze_dedup_feasibility(self.results)

        self.assertEqual(report["raw"]["cross_run_reused_attempts"], 0)
        self.assertEqual(report["shadow"]["cross_run_reused_attempts"], 1)
        self.assertEqual(report["shadow"]["cross_run_savings_ratio"], 0.5)
        self.assertEqual(report["captures"]["valid_rows"], 2)
        self.assertEqual(
            report["captures"]["candidate_count_distribution"], {"1": 2}
        )
        self.assertEqual(report["decision"], "proceed_to_shadow")

    def test_normalization_keeps_semantic_variables(self) -> None:
        first, first_meta = normalize_dedup_request(
            _request(candidate_id="11" * 16, existing_id="aa" * 16)
        )
        second, second_meta = normalize_dedup_request(
            _request(candidate_id="22" * 16, existing_id="bb" * 16)
        )
        changed, _ = normalize_dedup_request(
            _request(
                candidate_id="22" * 16,
                existing_id="bb" * 16,
                similarity="0.910",
            )
        )

        self.assertEqual(_canonical_sha256(first), _canonical_sha256(second))
        self.assertNotEqual(_canonical_sha256(first), _canonical_sha256(changed))
        self.assertEqual(first_meta["candidate_count"], 1)
        self.assertEqual(first_meta["existing_count"], 1)
        self.assertEqual(second_meta["identifier_count"], 2)

    def test_normalization_supports_dedup_single_memory_id_format(self) -> None:
        first, first_meta = normalize_dedup_request(
            _single_request(candidate_id="11" * 16, existing_id="aa" * 16)
        )
        second, second_meta = normalize_dedup_request(
            _single_request(candidate_id="22" * 16, existing_id="bb" * 16)
        )

        self.assertEqual(_canonical_sha256(first), _canonical_sha256(second))
        self.assertEqual(first_meta["candidate_count"], 1)
        self.assertEqual(first_meta["existing_count"], 1)
        self.assertEqual(second_meta["identifier_count"], 2)

    def test_capture_hash_mismatch_causes_no_go(self) -> None:
        self.write_capture_attempt(
            "run-1",
            "s001",
            business_attempt_id="attempt-1",
            request=_request(candidate_id="11" * 16),
            assistant_content=json.dumps(
                [{"candidate_id": "11" * 16, "decision": "update"}]
            ),
        )
        self.write_capture_attempt(
            "run-2",
            "s001",
            business_attempt_id="attempt-2",
            request=_request(candidate_id="22" * 16),
            assistant_content='[{"action":"update"}]',
            capture_mutator=lambda row: row.__setitem__("response_body_sha256", "0" * 64),
        )

        report = analyze_dedup_feasibility(self.results)

        self.assertEqual(report["decision"], "no_go")
        self.assertEqual(report["captures"]["invalid_rows"], 1)
        self.assertIn(
            "response_body_sha256_mismatch",
            report["captures"]["invalid_reasons"],
        )

    def test_same_shadow_key_with_different_outputs_causes_no_go(self) -> None:
        self.write_capture_attempt(
            "run-1",
            "s001",
            business_attempt_id="attempt-1",
            request=_request(candidate_id="11" * 16),
            assistant_content=json.dumps(
                [{"candidate_id": "11" * 16, "decision": "update"}]
            ),
        )
        self.write_capture_attempt(
            "run-2",
            "s001",
            business_attempt_id="attempt-2",
            request=_request(candidate_id="22" * 16),
            assistant_content=json.dumps(
                [{"candidate_id": "22" * 16, "decision": "skip"}]
            ),
        )

        report = analyze_dedup_feasibility(self.results)

        self.assertEqual(report["decision"], "no_go")
        self.assertEqual(report["shadow"]["conflicting_key_count"], 1)

    def test_capture_in_only_one_run_is_blocked(self) -> None:
        self.write_capture_attempt(
            "run-1",
            "s001",
            business_attempt_id="attempt-1",
            request=_request(candidate_id="11" * 16),
            assistant_content='[{"action":"update"}]',
        )

        report = analyze_dedup_feasibility(self.results)

        self.assertEqual(report["decision"], "blocked_pending_capture")
        self.assertEqual(report["captures"]["runs_with_valid_capture"], 1)

    def test_cli_writes_report_without_touching_result_tree(self) -> None:
        audit = self.results / "run-1" / "samples/s001/attempt1/api_audit.jsonl"
        self.write_jsonl(
            audit,
            [
                {
                    "event": "model_call_attempt",
                    "stage": "dedup.batch",
                    "status": "success",
                    "http_status": 200,
                    "protocol_issue": "",
                    "input_sha256": "a" * 64,
                }
            ],
        )
        before = sorted(
            path.relative_to(self.results).as_posix()
            for path in self.results.rglob("*")
            if path.is_file()
        )
        output = Path(self.temporary.name) / "report.json"

        exit_code = main([str(self.results), "--output", str(output)])

        self.assertEqual(exit_code, 0)
        self.assertTrue(output.is_file())
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["decision"], "blocked_pending_capture")
        after = sorted(
            path.relative_to(self.results).as_posix()
            for path in self.results.rglob("*")
            if path.is_file()
        )
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
