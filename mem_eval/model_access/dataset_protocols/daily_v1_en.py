"""Source-native English extended daily-v1 protocols (GroupMemBench and HaluMem)."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from mem_eval.common.contracts.benchmark import QueryCase, ResponseContract
from mem_eval.common.contracts.task_protocol import (
    AnswerInput,
    AnswerResult,
    JudgePlan,
    JudgeRequest,
    JudgeResult,
    ModelPrompt,
    PromptMessage,
    TaskProtocol,
)

GROUPMEMBENCH_EVAL_PROFILE = "groupmembench-semantic-qa-v1"
GROUPMEMBENCH_QA_PROFILE = "groupmembench-qa-v1"

HALUMEM_EVAL_PROFILE = "halumem-qa-three-way-v1"
HALUMEM_QA_PROFILE = "halumem-qa-v1"


def strip_thinking_and_fence(text: str) -> str:
    """Remove model thinking tags and markdown code fences from raw LLM output."""
    cleaned = text.strip()
    if "</think>" in cleaned:
        cleaned = cleaned.rsplit("</think>", 1)[1].strip()
    if "</judge_thinking>" in cleaned:
        cleaned = cleaned.rsplit("</judge_thinking>", 1)[1].strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(
            lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]
        ).strip()
    return cleaned


def extract_json_object(text: str, label: str) -> dict[str, Any]:
    """Extract and parse the outermost JSON object from judge text."""
    cleaned = strip_thinking_and_fence(text)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"{label} judge output has no JSON object")
    payload = json.loads(cleaned[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError(f"{label} judge JSON must be an object")
    return payload


def extract_answer_text(raw_output: str) -> str:
    """Extract the final answer payload after optional ANSWER/答案 prefixes."""
    cleaned = strip_thinking_and_fence(raw_output)
    match = re.search(
        r"(?:^|\n)\s*(?:ANSWER|最终答案|答案)\s*[:：]\s*(.+)$",
        cleaned,
        re.DOTALL | re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()
    return cleaned


def format_memories_en(contexts: Sequence[str]) -> str:
    if not contexts:
        return "(No relevant memories retrieved)"
    return "\n".join(f"[{idx}] {text}" for idx, text in enumerate(contexts, start=1))


class GroupMemBenchProtocol(TaskProtocol):
    """GroupMemBench multi-party group-chat QA with Correct/Incorrect/Unclear semantic judge."""

    protocol_id = "groupmembench.semantic-qa.v1"
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        _ = self
        memories_block = format_memories_en(contexts)
        time_note = f"\nQuestion time: {query.question_time}" if query.question_time else ""
        prompt_text = (
            "You are answering a question from a multi-party group chat using only the retrieved "
            "memories below.\n"
            "Pay close attention to speaker identities, who is asking, channels/topics, and any "
            "updates or corrections over time.\n"
            "If the retrieved memories do not contain enough evidence to answer the question, "
            "explicitly state that the information is not available in the memories rather than "
            "guessing.\n\n"
            f"Retrieved Memories:\n{memories_block}\n"
            f"{time_note}\n"
            f"{query.question}\n\n"
            "Provide a concise, accurate answer grounded in the memories."
        )
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(memories_block,),
            prompt=ModelPrompt((PromptMessage("user", prompt_text),)),
            metadata={
                "evaluation_profile_id": GROUPMEMBENCH_EVAL_PROFILE,
                "qa_prompt_profile_id": GROUPMEMBENCH_QA_PROFILE,
                "answer_prompt_id": "groupmembench-qa-v1",
            },
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        _ = self
        return AnswerResult(answer=extract_answer_text(raw_output), raw=raw_output)

    def build_judge_plan(self, query: QueryCase, answer: AnswerResult) -> JudgePlan:
        _ = self
        refs = "; ".join(query.evaluation.reference_answers) or "(no reference answer)"
        abstention_hint = (
            "\nNote: This is an abstention/unanswerable question. The answer is Correct only if "
            "it clearly indicates the requested information is missing/unknown/not mentioned "
            "without fabricating facts."
            if query.response_contract == ResponseContract.ABSTENTION
            else ""
        )
        judge_prompt = (
            "Evaluate whether the candidate answer semantically matches the reference answer for "
            "this group-chat memory question.\n"
            "Focus on factual accuracy, speaker/entity attribution, and required key details "
            "rather than exact phrasing."
            f"{abstention_hint}\n\n"
            f"Question:\n{query.question}\n\n"
            f"Reference Answer:\n{refs}\n\n"
            f"Candidate Answer:\n{answer.answer}\n\n"
            'Return JSON only: {"reasoning": "one brief sentence", '
            '"verdict": "Correct" | "Incorrect" | "Unclear"}.'
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt(
                        (
                            PromptMessage(
                                "system",
                                "You are an impartial evaluation judge. Output valid JSON only.",
                            ),
                            PromptMessage("user", judge_prompt),
                        )
                    ),
                    metadata={"judge_prompt_id": "groupmembench-semantic-qa-v1"},
                ),
            ),
        )

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: Sequence[str],
    ) -> JudgeResult:
        _ = self
        del query, answer, plan
        if len(raw_outputs) != 1:
            raise ValueError("GroupMemBench expects exactly 1 judge output")
        raw = raw_outputs[0]
        try:
            payload = extract_json_object(raw, "GroupMemBench")
            verdict_raw = str(payload.get("verdict") or "").strip().lower()
            reasoning = str(payload.get("reasoning") or "").strip()
        except (ValueError, json.JSONDecodeError):
            verdict_raw = "unclear"
            reasoning = "Unparsed judge output"

        if verdict_raw in {"correct", "yes", "pass"}:
            verdict = "Correct"
        elif verdict_raw in {"incorrect", "wrong", "no", "fail"}:
            verdict = "Incorrect"
        else:
            verdict = "Unclear"

        passed = verdict == "Correct"
        val = 1.0 if passed else 0.0
        return JudgeResult(
            score=val,
            passed=passed,
            rationale=reasoning,
            primary_metric_name="groupmembench_accuracy",
            primary_metric_value=val,
            metadata={"verdict": verdict},
        )


class HaluMemProtocol(TaskProtocol):
    """HaluMem QA with three-way verdict (Correct / Hallucination / Omission)."""

    protocol_id = "halumem.qa-three-way.v1"
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        _ = self
        memories_block = format_memories_en(contexts)
        time_note = f"\nQuestion time: {query.question_time}" if query.question_time else ""
        prompt_text = (
            "Answer the question strictly based on the retrieved user memories below.\n"
            "Do NOT fabricate or hallucinate facts that are not supported by the memories. "
            "If the memories do not contain enough information to answer, clearly state that you "
            "do not know or that the information is not in memory.\n\n"
            f"Retrieved Memories:\n{memories_block}\n"
            f"{time_note}\n"
            f"Question: {query.question}\n\n"
            "Answer concisely and faithfully."
        )
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(memories_block,),
            prompt=ModelPrompt((PromptMessage("user", prompt_text),)),
            metadata={
                "evaluation_profile_id": HALUMEM_EVAL_PROFILE,
                "qa_prompt_profile_id": HALUMEM_QA_PROFILE,
                "answer_prompt_id": "halumem-qa-v1",
            },
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        _ = self
        return AnswerResult(answer=extract_answer_text(raw_output), raw=raw_output)

    def build_judge_plan(self, query: QueryCase, answer: AnswerResult) -> JudgePlan:
        _ = self
        refs = "; ".join(query.evaluation.reference_answers) or "(no reference answer)"
        ev_items = query.evaluation.metadata.get("evidence") or []
        ev_lines: list[str] = []
        for item in ev_items:
            if isinstance(item, dict) and item.get("memory_content"):
                ev_lines.append(f"- {item['memory_content']}")
            elif isinstance(item, str) and item.strip():
                ev_lines.append(f"- {item.strip()}")
        evidence_block = "\n".join(ev_lines) if ev_lines else "(none provided)"
        judge_prompt = (
            "Classify the candidate answer into exactly one of three verdicts: "
            "Correct, Hallucination, or Omission.\n"
            "- Correct: Matches the reference answer factually (including proper abstention when "
            "the reference answer indicates unanswerable/unknown).\n"
            "- Omission: Fails to answer, says 'I don't know' when an answer exists in "
            "reference/evidence, or omits the key answer without inventing false facts.\n"
            "- Hallucination: States incorrect, contradictory, or fabricated facts unsupported "
            "by the reference answer/evidence.\n\n"
            f"Question: {query.question}\n"
            f"Reference Answer: {refs}\n"
            f"Supporting Evidence:\n{evidence_block}\n\n"
            f"Candidate Answer: {answer.answer}\n\n"
            'Return JSON only: {"reasoning": "one brief sentence", '
            '"verdict": "Correct" | "Hallucination" | "Omission"}.'
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt(
                        (
                            PromptMessage(
                                "system",
                                "You are evaluating memory QA faithfulness. "
                                "Output valid JSON only.",
                            ),
                            PromptMessage("user", judge_prompt),
                        )
                    ),
                    metadata={"judge_prompt_id": "halumem-qa-three-way-v1"},
                ),
            ),
        )

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: Sequence[str],
    ) -> JudgeResult:
        _ = self
        del query, answer, plan
        if len(raw_outputs) != 1:
            raise ValueError("HaluMem expects exactly 1 judge output")
        payload = extract_json_object(raw_outputs[0], "HaluMem")
        verdict_raw = str(payload.get("verdict") or "").strip().lower()
        reasoning = str(payload.get("reasoning") or "").strip()
        if verdict_raw == "correct":
            verdict = "Correct"
        elif verdict_raw == "hallucination":
            verdict = "Hallucination"
        elif verdict_raw == "omission":
            verdict = "Omission"
        else:
            raise ValueError(f"Unexpected HaluMem verdict: {verdict_raw!r}")

        passed = verdict == "Correct"
        val = 1.0 if passed else 0.0
        return JudgeResult(
            score=val,
            passed=passed,
            rationale=reasoning,
            primary_metric_name="halumem_accuracy",
            primary_metric_value=val,
            metadata={
                "verdict": verdict,
                "halumem_hallucination": 1.0 if verdict == "Hallucination" else 0.0,
                "halumem_omission": 1.0 if verdict == "Omission" else 0.0,
            },
        )


__all__ = [
    "GROUPMEMBENCH_EVAL_PROFILE",
    "GROUPMEMBENCH_QA_PROFILE",
    "HALUMEM_EVAL_PROFILE",
    "HALUMEM_QA_PROFILE",
    "GroupMemBenchProtocol",
    "HaluMemProtocol",
    "extract_answer_text",
    "extract_json_object",
    "format_memories_en",
    "strip_thinking_and_fence",
]
