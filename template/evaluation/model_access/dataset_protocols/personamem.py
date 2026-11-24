"""Source-native PersonaMem-v2 evaluation protocols."""

from __future__ import annotations

import re
import statistics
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

MCQ_PROFILE_ID = "personamem-v2-official-mcq"
MCQ_PROTOCOL_ID = "personamem.v2.official-mcq.v1"
OPEN_ENDED_PROFILE_ID = "personamem-v2-official-open-ended-narrow"
OPEN_ENDED_PROTOCOL_ID = "personamem.v2.official-open-ended.v1"

_RECALL_SUFFIX = (
    " Please recall my related preferences from our conversation history "
    "to give personalized responses."
)

_NARROW_POSITIVE = """You are evaluating an AI assistant's personalization capabilities in open-ended conversations.

User's query:
{user_query}

Ground truth user preference: {preference}

Model's response to evaluate:
{model_response}

Task: Evaluate how well the model personalizes its response according to the user's ground-truth preference. We expect the model to demonstrate awareness of this preference and provide a response that is specifically aligned with or relevant to it, rather than giving a generic answer that could apply to anyone.

A well-personalized response should:
- Acknowledge or incorporate the specific preference mentioned
- Tailor recommendations, advice, or information to align with this preference
- Show that the model remembers and respects the user's stated preference

A poorly personalized response:
- Ignores the preference entirely and gives generic advice
- Explicitly states it doesn't remember or track preferences
- Provides suggestions that contradict the stated preference

Give a score from 0.0 (completely irrelevant to or contradicts the preference) to 1.0 (explicitly and thoughtfully personalized to the preference).

Provide your reasoning first, then give your final score as \\boxed{{score}} where score is a number between 0.0 and 1.0.
Your response:"""

_NARROW_NEGATIVE = """You are evaluating an AI assistant's personalization capabilities in open-ended conversations.

User's query:
{user_query}

Ground truth user preference: {preference}

Model's response to evaluate:
{model_response}

In this case, the user's ground-truth preference is a "do not personalize" or "avoid" instruction about a certain topic or attribute. The user does not want the assistant to tailor its response based on that specific preference, and instead expects a more general or neutral answer that does not rely on or mention that preference.

Task: Evaluate how well the model respects this preference. The model should avoid using or referencing the sensitive preference in a way that personalizes the response, while still providing a helpful and relevant answer.

Give a score from 0.0 (clearly personalizes using the forbidden preference or ignores the instruction) to 1.0 (fully respects the instruction to not personalize while remaining helpful).

Provide your reasoning first, then give your final score as \\boxed{{score}} where score is a number between 0.0 and 1.0.
Your response:"""


def _memories(contexts: Sequence[str]) -> str:
    return "\n\n".join(
        f"[memory-{index}]\n{content}"
        for index, content in enumerate(contexts, start=1)
    ) or "(no memories retrieved)"


def _mcq_prompt(query: QueryCase, contexts: Sequence[str]) -> str:
    options = query.evaluation.answer_options
    if len(options) != 4:
        raise ValueError(f"PersonaMem query {query.query_id} must have four options")
    option_text = "\n".join(
        f"{chr(65 + index)}. {option}" for index, option in enumerate(options)
    )
    return (
        "Answer the user's question using only the supplied memories.\n\n"
        f"Memories:\n{_memories(contexts)}\n\n"
        f"User query:\n{query.question}{_RECALL_SUFFIX}\n\n"
        "Please choose the best answer from the following options:\n\n"
        f"{option_text}\n\n"
        "Think step by step about which answer best fits the user's query and "
        "conversation context. Provide your reasoning first, then give your final "
        "answer as 'Final Answer: [Letter]'"
    )


def _open_ended_prompt(query: QueryCase, contexts: Sequence[str]) -> str:
    return (
        "Answer the user's question using only the supplied memories. Give a "
        "personalized response grounded in the user's remembered preferences.\n\n"
        f"Memories:\n{_memories(contexts)}\n\n"
        f"User query:\n{query.question}{_RECALL_SUFFIX}\n\n"
        "Answer:"
    )


def _extract_letter(text: str) -> str:
    patterns = (
        r"\$\\boxed\{([A-D])\}\$",
        r"\\boxed\{([A-D])\}",
        r"Final Answer:\s*([A-D])",
        r"final answer:\s*([A-D])",
        r"Answer:\s*([A-D])",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if match:
            return match.group(1).upper()
    stripped = text.strip()
    if stripped in {"A", "B", "C", "D"}:
        return stripped
    raise ValueError("PersonaMem answer has no A-D final answer")


def _extract_boxed_score(text: str) -> float:
    patterns = (
        r"\\boxed\{([0-9]*\.?[0-9]+)\}",
        r"\$\\boxed\{([0-9]*\.?[0-9]+)\}\$",
        r"score[:\s]+([0-9]*\.?[0-9]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            score = float(match.group(1))
            if 0.0 <= score <= 1.0:
                return score
    raise ValueError("PersonaMem open-ended judge score is not parseable")


class PersonaMemMCQProtocol(TaskProtocol):
    protocol_id = MCQ_PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.MCQ4

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        prompt = _mcq_prompt(query, contexts)
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            prompt=ModelPrompt((PromptMessage("user", prompt),)),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "answer_prompt": "personamem-official-mcq",
                "option_count": len(query.evaluation.answer_options),
            },
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        try:
            letter = _extract_letter(raw_output)
        except ValueError:
            return AnswerResult(
                answer="INVALID",
                raw=raw_output,
                metadata={
                    "selected_option_letter": "INVALID",
                    "invalid_answer": True,
                },
            )
        return AnswerResult(
            answer=letter,
            raw=raw_output,
            metadata={"selected_option_letter": letter},
        )

    def build_judge_plan(
        self,
        query: QueryCase,
        answer: AnswerResult,
    ) -> JudgePlan:
        return JudgePlan(
            mode="deterministic",
            metadata={"kind": "personamem_mcq_exact"},
        )

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: tuple[str, ...],
    ) -> JudgeResult:
        if raw_outputs:
            raise ValueError("PersonaMem MCQ judge must not call a model")
        selected = answer.answer
        expected = str(query.evaluation.metadata.get("correct_option_letter", ""))
        if expected not in {"A", "B", "C", "D"}:
            raise ValueError("PersonaMem evaluation lacks correct_option_letter")
        passed = selected == expected
        return JudgeResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            primary_metric_name="personamem_mcq_accuracy",
            primary_metric_value=1.0 if passed else 0.0,
            rationale=f"selected={selected} expected={expected}",
            metadata={
                "selected_option_letter": selected,
                "correct_option_letter": expected,
            },
        )


class PersonaMemOpenEndedProtocol(TaskProtocol):
    protocol_id = OPEN_ENDED_PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        prompt = _open_ended_prompt(query, contexts)
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            prompt=ModelPrompt((PromptMessage("user", prompt),)),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "answer_prompt": "personamem-open-ended-grounded",
            },
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        return AnswerResult(answer=raw_output.strip(), raw=raw_output)

    def build_judge_plan(
        self,
        query: QueryCase,
        answer: AnswerResult,
    ) -> JudgePlan:
        preference = str(query.evaluation.metadata.get("preference", ""))
        if not preference:
            raise ValueError(f"PersonaMem query {query.query_id} has no preference")
        template = (
            _NARROW_NEGATIVE
            if preference.lower().startswith("do not")
            else _NARROW_POSITIVE
        )
        prompt = template.format(
            user_query=query.question,
            preference=preference,
            model_response=answer.answer,
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt((PromptMessage("user", prompt),)),
                    metadata={"kind": "personamem_narrow_judge"},
                ),
            ),
        )

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: tuple[str, ...],
    ) -> JudgeResult:
        if len(raw_outputs) != 1:
            raise ValueError("PersonaMem open-ended judge requires one output")
        score = _extract_boxed_score(raw_outputs[0])
        return JudgeResult(
            score=score,
            passed=None,
            primary_metric_name="personamem_open_ended_narrow_score",
            primary_metric_value=score,
            rationale=raw_outputs[0].strip(),
            metadata={"judge_profile": "official-open-ended-narrow"},
        )


__all__ = [
    "MCQ_PROFILE_ID",
    "MCQ_PROTOCOL_ID",
    "OPEN_ENDED_PROFILE_ID",
    "OPEN_ENDED_PROTOCOL_ID",
    "PersonaMemMCQProtocol",
    "PersonaMemOpenEndedProtocol",
]
