"""Source-native LongMemEval answer and judge protocol."""

from __future__ import annotations

import re
from collections.abc import Sequence

from ...contracts.benchmark import QueryCase, ResponseContract
from ...contracts.task_protocol import (
    AnswerInput,
    AnswerResult,
    JudgePlan,
    JudgeRequest,
    JudgeResult,
    ModelPrompt,
    PromptMessage,
    TaskProtocol,
)
from ...metrics.mem0_longmemeval_prompt import (
    get_answer_generation_prompt as _get_answer_generation_prompt,
    get_judge_prompt as _get_judge_prompt,
)

PROFILE_ID = "longmemeval-cleaned-2025-09"
PROTOCOL_ID = "longmemeval.cleaned-2025-09.v2"


def _is_abstention(query: QueryCase) -> bool:
    return str(query.tags.get("abstention", "")).lower() == "true"


def _parse_yes_no(text: str) -> bool:
    normalized = text.strip().lower()
    marker = "</judge_thinking>"
    if marker in normalized:
        normalized = normalized.rsplit(marker, 1)[1].strip()
    normalized = normalized.strip("`*_ .!?\t\n\r")
    if normalized == "yes":
        return True
    if normalized == "no":
        return False
    yes = re.search(r"\byes\b", normalized)
    no = re.search(r"\bno\b", normalized)
    if yes and not no:
        return True
    if no and not yes:
        return False
    raise ValueError("LongMemEval judge output is not a yes/no verdict")


class LongMemEvalProtocol(TaskProtocol):
    protocol_id = PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        prompt_text = _get_answer_generation_prompt(
            question=query.question,
            search_results=[
                {"memory": content, "created_at": ""}
                for content in contexts
            ],
            question_date=query.question_time or "",
        )
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            prompt=ModelPrompt((PromptMessage("user", prompt_text),)),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "answer_prompt": "longmemeval-jiuwen-answer-v1",
            },
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        return AnswerResult(answer=raw_output.strip(), raw=raw_output)

    def build_judge_plan(
        self,
        query: QueryCase,
        answer: AnswerResult,
    ) -> JudgePlan:
        references = query.evaluation.reference_answers
        if len(references) != 1:
            raise ValueError(
                f"LongMemEval query {query.query_id} must have one reference answer"
            )
        prompt = _get_judge_prompt(
            question_type=query.raw_family,
            question_id=query.query_id,
            question=query.question,
            answer=references[0],
            response=answer.answer,
            question_date=query.question_time or "",
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt((PromptMessage("user", prompt),)),
                    metadata={"kind": "longmemeval_verdict"},
                ),
            ),
            metadata={
                "question_type": query.raw_family,
                "abstention": _is_abstention(query),
            },
        )

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: tuple[str, ...],
    ) -> JudgeResult:
        if len(raw_outputs) != 1:
            raise ValueError("LongMemEval requires exactly one judge output")
        passed = _parse_yes_no(raw_outputs[0])
        return JudgeResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            primary_metric_name="longmemeval_accuracy",
            primary_metric_value=1.0 if passed else 0.0,
            rationale=raw_outputs[0].strip(),
            metadata={
                "question_type": query.raw_family,
                "abstention": _is_abstention(query),
            },
        )


__all__ = ["LongMemEvalProtocol", "PROFILE_ID", "PROTOCOL_ID"]
