"""Source-native LoCoMo Refined answer, judge, and lexical evaluation."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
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

PROFILE_ID = "locomo-refined-v1.0.0"
PROTOCOL_ID = "locomo.refined-1.0.0.v1"

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)

_ANSWER_PROMPT = """Answer the question using only the memories supplied below.

Memories:
{memories}

Question: {question}

Return a direct, concise answer. Do not explain your reasoning."""

_REFINED_JUDGE = """Your task is to label an answer as ’CORRECT’ or ’WRONG’ given:
(1) a question,
(2) a gold (ground truth) answer,
(3) a generated answer.

Core principle — Inclusion + Non-contradiction
- Be GENEROUS: if the generated answer clearly includes the gold’s key content (or a clear paraphrase of the same content) and does not contradict it, mark CORRECT — even if extra details are added.
- Mark WRONG only when the generated answer does not include the gold’s content, changes it, or contradicts it.

TIME (strict granularity; relative form equivalence; no calendar math)
- Granularity must match exactly: HOUR↔HOUR, DAY↔DAY, MONTH↔MONTH, YEAR↔YEAR.
  Do not answer a gold at a different time unit — even if the numeric value overlaps. Do not answer a month-level gold with a specific day, nor a year with a specific month/day/hour, etc.
  (e.g., gold = "July 26, 2019" [DAY]; generated = "2019-07-26 08:09:17" [includes Second] → WRONG)
- Do NOT convert relative ↔ absolute. If the gold uses a relative time expression, the generated answer must also use a relative form (or a clear paraphrase of that same form), not a computed date/range.
- Treat harmless modifiers in relative forms (e.g., “the/last/previous/just prior”) as equivalent when both the anchor date and the time unit are the same.

- Lists of DISTINCT facts:
- If the gold answer lists multiple distinct facts (joined by "and", commas, or slashes), the generated answer must cover **all** of them.
- Extra non-contradictory items **generally count as WRONG**.
    - Example: gold = A, B, C ; gen = A, B, C → CORRECT
    - Example: gold = A, B, C ; gen = A, B, C, D → WRONG
- Exception: If a gold element is elaborated or split into finer details in the generated answer (e.g., C → C, C′), it is still considered CORRECT.

Preference/Benefit Questions (e.g., "what X likes/values most")
- If gold lists multiple reasons/aspects, the generated answer only needs to include **any one** of them without contradiction to be CORRECT.

Now it's time for the real question:
Question: {question}
Gold answer: {gold_answer}
Generated answer: {generated_answer}

Do NOT include both CORRECT and WRONG in your response, or it will break the evaluation script.

Just return the label CORRECT or WRONG in a json format with the key as "label":

```json
{{
    "label": "CORRECT" or "WRONG"
}}
```"""


def _memories(contexts: Sequence[str]) -> str:
    return "\n\n".join(
        f"[memory-{index}]\n{content}"
        for index, content in enumerate(contexts, start=1)
    ) or "(no memories retrieved)"


def _extract_json_object(text: str) -> dict[str, object]:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        stripped = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end < start:
        raise ValueError("LoCoMo judge output has no JSON object")
    payload = json.loads(stripped[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("LoCoMo judge JSON must be an object")
    return payload


def _tokenize(text: str) -> list[str]:
    return [token.lower() for token in _TOKEN_RE.findall(text)]


def _token_f1(prediction: str, reference: str) -> float:
    predicted = _tokenize(prediction)
    expected = _tokenize(reference)
    if not predicted or not expected:
        return 0.0
    overlap = sum((Counter(predicted) & Counter(expected)).values())
    if overlap == 0:
        return 0.0
    precision = overlap / len(predicted)
    recall = overlap / len(expected)
    return 2 * precision * recall / (precision + recall)


def _bleu1(prediction: str, reference: str) -> float:
    predicted = _tokenize(prediction)
    expected = _tokenize(reference)
    if not predicted or not expected:
        return 0.0
    overlap = sum((Counter(predicted) & Counter(expected)).values())
    precision = overlap / len(predicted)
    if precision <= 0:
        return 0.0
    brevity = (
        math.exp(1.0 - len(expected) / len(predicted))
        if len(predicted) < len(expected)
        else 1.0
    )
    return brevity * precision


class LoCoMoRefinedProtocol(TaskProtocol):
    protocol_id = PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        prompt = _ANSWER_PROMPT.format(
            memories=_memories(contexts),
            question=query.question,
        )
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            prompt=ModelPrompt((PromptMessage("user", prompt),)),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "answer_prompt": "locomo-refined-grounded-answer",
                "official_answer_prompt": False,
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
        if not references:
            raise ValueError(f"LoCoMo query {query.query_id} has no reference answer")
        requests = tuple(
            JudgeRequest(
                prompt=ModelPrompt(
                    (
                        PromptMessage(
                            "user",
                            _REFINED_JUDGE.format(
                                question=query.question,
                                gold_answer=reference,
                                generated_answer=answer.answer,
                            ),
                        ),
                    )
                ),
                metadata={
                    "kind": "locomo_refined_verdict",
                    "reference_index": index,
                },
            )
            for index, reference in enumerate(references)
        )
        return JudgePlan(mode="llm", requests=requests)

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: tuple[str, ...],
    ) -> JudgeResult:
        if len(raw_outputs) != len(plan.requests):
            raise ValueError("LoCoMo judge output count differs from judge plan")
        labels: list[bool] = []
        rationales: list[str] = []
        for raw in raw_outputs:
            payload = _extract_json_object(raw)
            label = str(payload.get("label", "")).strip().upper()
            if label not in {"CORRECT", "WRONG"}:
                raise ValueError(f"unsupported LoCoMo judge label: {label!r}")
            labels.append(label == "CORRECT")
            rationales.append(label)
        passed = any(labels)
        first_reference = query.evaluation.primary_reference_answer
        return JudgeResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            primary_metric_name="locomo_refined_judge_pass_rate",
            primary_metric_value=1.0 if passed else 0.0,
            rationale=" | ".join(rationales),
            metadata={
                "passed_reference_index": labels.index(True) if passed else None,
                "lexical_f1": _token_f1(answer.answer, first_reference),
                "lexical_bleu1": _bleu1(answer.answer, first_reference),
            },
        )


__all__ = ["LoCoMoRefinedProtocol", "PROFILE_ID", "PROTOCOL_ID"]
