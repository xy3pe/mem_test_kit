"""Source-native LongMemEval answer and judge protocol."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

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
from mem_eval.metrics.mem0_longmemeval_prompt import (
    get_answer_generation_prompt as _get_answer_generation_prompt,
)
from mem_eval.metrics.mem0_longmemeval_prompt import (
    get_judge_prompt as _get_judge_prompt,
)
from mem_eval.metrics.mem0_longmemeval_prompt import (
    render_answer_memories,
)
from mem_eval.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_COMPETITION_PROFILE_ID,
    QAPromptProfile,
    render_aml_accuracy_prompt,
    render_aml_answer_prompt,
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


def _parse_aml_label(text: str) -> bool:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        stripped = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end < start:
        raise ValueError("LongMemEval AML judge output has no JSON object")
    payload = json.loads(stripped[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("LongMemEval AML judge output must be a JSON object")
    label = str(payload.get("label", "")).strip().upper()
    if label not in {"CORRECT", "WRONG"}:
        raise ValueError("LongMemEval AML judge output has no CORRECT/WRONG label")
    return label == "CORRECT"


class LongMemEvalProtocol(TaskProtocol):
    """LongMemEval answer generation and LLM judge protocol."""

    protocol_id = PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def __init__(self, qa_prompt_profile: QAPromptProfile) -> None:
        if qa_prompt_profile.source_id != "longmemeval":
            raise ValueError("LongMemEval protocol requires a LongMemEval prompt profile")
        self.qa_prompt_profile = qa_prompt_profile

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        if self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID:
            context_fragment = "\n".join(contexts) or "(no memories retrieved)"
            prompt_text = render_aml_answer_prompt(
                question=query.question,
                memories=contexts,
            )
            answer_prompt_id = "aml-longmemeval-answer-v1"
        else:
            search_results = [{"memory": content, "created_at": ""} for content in contexts]
            context_fragment = render_answer_memories(search_results)
            prompt_text = _get_answer_generation_prompt(
                question=query.question,
                search_results=search_results,
                question_date=query.question_time or "",
            )
            answer_prompt_id = "longmemeval-jiuwen-answer-v1"
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(context_fragment,),
            prompt=ModelPrompt((PromptMessage("user", prompt_text),)),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                "answer_prompt": answer_prompt_id,
            },
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        _ = self
        return AnswerResult(answer=raw_output.strip(), raw=raw_output)

    def build_judge_plan(
        self,
        query: QueryCase,
        answer: AnswerResult,
    ) -> JudgePlan:
        references = query.evaluation.reference_answers
        if len(references) != 1:
            raise ValueError(f"LongMemEval query {query.query_id} must have one reference answer")
        if self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID:
            prompt = render_aml_accuracy_prompt(
                question=query.question,
                gold_answer=references[0],
                generated_answer=answer.answer,
            )
        else:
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
                    metadata={
                        "kind": "longmemeval_verdict",
                        "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                    },
                ),
            ),
            metadata={
                "question_type": query.raw_family,
                "abstention": _is_abstention(query),
                "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
            },
        )

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: Sequence[str],
    ) -> JudgeResult:
        del answer, plan
        if len(raw_outputs) != 1:
            raise ValueError("LongMemEval requires exactly one judge output")
        passed = (
            _parse_aml_label(raw_outputs[0])
            if self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID
            else _parse_yes_no(raw_outputs[0])
        )
        return JudgeResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            primary_metric_name="longmemeval_accuracy",
            primary_metric_value=1.0 if passed else 0.0,
            rationale=raw_outputs[0].strip(),
            metadata={
                "question_type": query.raw_family,
                "abstention": _is_abstention(query),
                "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
            },
        )


__all__ = ["PROFILE_ID", "PROTOCOL_ID", "LongMemEvalProtocol"]
