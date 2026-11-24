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

PROFILE_ID = "longmemeval-cleaned-2025-09"
PROTOCOL_ID = "longmemeval.cleaned-2025-09.v1"

_ANSWER_PROMPT = """I will give you several facts extracted from history chats between you and a user. Please answer the question based on the relevant facts.


History Chats:

{facts}

Current Date: {question_date}
Question: {question}
Answer:"""

_GENERAL_JUDGE = """I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no.

Question: {question}

Correct Answer: {answer}

Model Response: {response}

Is the model response correct? Answer yes or no only."""

_TEMPORAL_JUDGE = """I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. In addition, do not penalize off-by-one errors for the number of days. If the question asks for the number of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer is 18), the model's response is still correct.

Question: {question}

Correct Answer: {answer}

Model Response: {response}

Is the model response correct? Answer yes or no only."""

_UPDATE_JUDGE = """I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response contains some previous information along with an updated answer, the response should be considered as correct as long as the updated answer is the required answer.

Question: {question}

Correct Answer: {answer}

Model Response: {response}

Is the model response correct? Answer yes or no only."""

_PREFERENCE_JUDGE = """I will give you a question, a rubric for desired personalized response, and a response from a model. Please answer yes if the response satisfies the desired response. Otherwise, answer no. The model does not need to reflect all the points in the rubric. The response is correct as long as it recalls and utilizes the user's personal information correctly.

Question: {question}

Rubric: {answer}

Model Response: {response}

Is the model response correct? Answer yes or no only."""

_ABSTENTION_JUDGE = """I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if the model correctly identifies the question as unanswerable. The model could say that the information is incomplete, or some other information is given but the asked information is not.

Question: {question}

Explanation: {answer}

Model Response: {response}

Does the model correctly identify the question as unanswerable? Answer yes or no only."""


def _facts(contexts: Sequence[str]) -> str:
    return "\n\n".join(
        f"- {content}" for content in contexts
    ) or "(No relevant facts found)"


def _is_abstention(query: QueryCase) -> bool:
    return str(query.tags.get("abstention", "")).lower() == "true"


def _judge_prompt(query: QueryCase, answer: str, reference: str) -> str:
    if _is_abstention(query):
        template = _ABSTENTION_JUDGE
    elif query.raw_family == "temporal-reasoning":
        template = _TEMPORAL_JUDGE
    elif query.raw_family == "knowledge-update":
        template = _UPDATE_JUDGE
    elif query.raw_family == "single-session-preference":
        template = _PREFERENCE_JUDGE
    elif query.raw_family in {
        "single-session-user",
        "single-session-assistant",
        "multi-session",
    }:
        template = _GENERAL_JUDGE
    else:
        raise ValueError(f"unsupported LongMemEval question type: {query.raw_family}")
    return template.format(question=query.question, answer=reference, response=answer)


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
        prompt_text = _ANSWER_PROMPT.format(
            facts=_facts(contexts),
            question_date=query.question_time or "",
            question=query.question,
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
                "answer_prompt": "longmemeval-facts",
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
        prompt = _judge_prompt(query, answer.answer, references[0])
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
