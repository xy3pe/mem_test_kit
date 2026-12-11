"""Source-native PersonaMem-v2 evaluation protocols."""

from __future__ import annotations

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
from mem_eval.model_access.dataset_protocols.qa_prompt_profiles import (
    AML_COMPETITION_PROFILE_ID,
    PERSONAMEM_NARROW_NEGATIVE,
    PERSONAMEM_NARROW_POSITIVE,
    PERSONAMEM_RECALL_SUFFIX,
    QAPromptProfile,
    render_aml_personamem_mcq_instruction,
)

MCQ_PROFILE_ID = "personamem-v2-official-mcq"
MCQ_PROTOCOL_ID = "personamem.v2.official-mcq.v1"
OPEN_ENDED_PROFILE_ID = "personamem-v2-official-open-ended-narrow"
OPEN_ENDED_PROTOCOL_ID = "personamem.v2.official-open-ended.v1"


def _memories(contexts: Sequence[str]) -> str:
    return (
        "\n\n".join(
            f"[memory-{index}]\n{content}" for index, content in enumerate(contexts, start=1)
        )
        or "(no memories retrieved)"
    )


def _mcq_prompt(query: QueryCase, contexts: Sequence[str]) -> str:
    options = query.evaluation.answer_options
    if len(options) != 4:
        raise ValueError(f"PersonaMem query {query.query_id} must have four options")
    option_text = "\n".join(f"{chr(65 + index)}. {option}" for index, option in enumerate(options))
    return (
        "Answer the user's question using only the supplied memories.\n\n"
        f"Memories:\n{_memories(contexts)}\n\n"
        f"User query:\n{query.question}{PERSONAMEM_RECALL_SUFFIX}\n\n"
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
        f"User query:\n{query.question}{PERSONAMEM_RECALL_SUFFIX}\n\n"
        "Answer:"
    )


def _aml_mcq_prompt(query: QueryCase, contexts: Sequence[str]) -> tuple[PromptMessage, ...]:
    options = query.evaluation.answer_options
    instruction = render_aml_personamem_mcq_instruction(options)
    return (
        PromptMessage("user", f"Retrieved conversation context:\n{_memories(contexts)}"),
        PromptMessage("user", f"{query.question}{PERSONAMEM_RECALL_SUFFIX}"),
        PromptMessage("system", instruction),
    )


def _aml_open_ended_prompt(
    query: QueryCase,
    contexts: Sequence[str],
) -> tuple[PromptMessage, ...]:
    return (
        PromptMessage("user", f"Retrieved conversation context:\n{_memories(contexts)}"),
        PromptMessage("user", f"{query.question}{PERSONAMEM_RECALL_SUFFIX}"),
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
    """PersonaMem-v2 4-option multiple-choice deterministic protocol."""

    protocol_id = MCQ_PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.MCQ4

    def __init__(self, qa_prompt_profile: QAPromptProfile) -> None:
        if qa_prompt_profile.source_id != "personamem":
            raise ValueError("PersonaMem protocol requires a PersonaMem prompt profile")
        self.qa_prompt_profile = qa_prompt_profile

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        if self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID:
            messages = _aml_mcq_prompt(query, contexts)
            answer_prompt_id = "aml-personamem-mcq-v1"
        else:
            messages = (PromptMessage("user", _mcq_prompt(query, contexts)),)
            answer_prompt_id = "personamem-official-mcq"
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(_memories(contexts),),
            prompt=ModelPrompt(messages),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                "answer_prompt": answer_prompt_id,
                "option_count": len(query.evaluation.answer_options),
            },
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        _ = self
        try:
            letter = _extract_letter(raw_output)
        except ValueError:
            return AnswerResult(
                answer="INVALID",
                raw=raw_output,
                metadata={"selected_option_letter": "INVALID", "invalid_answer": True},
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
        del query, answer
        return JudgePlan(
            mode="deterministic",
            metadata={
                "kind": "personamem_mcq_exact",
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
        _ = self
        del plan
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
    """PersonaMem-v2 open-ended narrow preference judge protocol."""

    protocol_id = OPEN_ENDED_PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def __init__(self, qa_prompt_profile: QAPromptProfile) -> None:
        if qa_prompt_profile.source_id != "personamem":
            raise ValueError("PersonaMem protocol requires a PersonaMem prompt profile")
        self.qa_prompt_profile = qa_prompt_profile

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        if self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID:
            messages = _aml_open_ended_prompt(query, contexts)
            answer_prompt_id = "aml-personamem-open-ended-v1"
        else:
            messages = (PromptMessage("user", _open_ended_prompt(query, contexts)),)
            answer_prompt_id = "personamem-open-ended-grounded"
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(_memories(contexts),),
            prompt=ModelPrompt(messages),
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
        preference = str(query.evaluation.metadata.get("preference", ""))
        if not preference:
            raise ValueError(f"PersonaMem query {query.query_id} has no preference")
        template = (
            PERSONAMEM_NARROW_NEGATIVE
            if preference.lower().startswith("do not")
            else PERSONAMEM_NARROW_POSITIVE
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
                    metadata={
                        "kind": "personamem_narrow_judge",
                        "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                    },
                ),
            ),
            metadata={"qa_prompt_profile_id": self.qa_prompt_profile.profile_id},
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
