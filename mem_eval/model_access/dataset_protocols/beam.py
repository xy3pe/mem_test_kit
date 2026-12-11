"""Source-native BEAM answer and rubric judge protocol."""

from __future__ import annotations

import json
import math
import statistics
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
    AML_BEAM_EQUIVALENCE_SYSTEM_PROMPT,
    AML_COMPETITION_PROFILE_ID,
    QAPromptProfile,
    render_aml_beam_batch_judge_prompt,
)

PROFILE_ID = "beam-b2da22e-official-rubric"
PROTOCOL_ID = "beam.b2da22e.official-rubric.v1"

_ANSWER_PROMPT = """You are an assistant that MUST answer questions using ONLY the information provided in the context below.

STRICT INSTRUCTIONS:
1. Answer ONLY based on the provided context
2. Do NOT use your internal knowledge

CONTEXT:
{context}

QUESTION:
{question}

ANSWER REQUIREMENTS:
- Be direct and concise
- Only output the answer to the question without any explanation

RESPONSE:"""  # noqa: E501

_RUBRIC_JUDGE = """You are an expert evaluator tasked with judging whether the LLM's response demonstrates compliance with the specified RUBRIC CRITERION.

## EVALUATION INPUTS
- RUBRIC CRITERION (what to check): {rubric_item}
- RESPONSE TO EVALUATE: {response}

## EVALUATION RUBRIC:
The rubric defines a specific requirement, constraint, or expected behavior that the LLM response should demonstrate.

**IMPORTANT**: Pay careful attention to whether the rubric specifies:
- Positive requirements (things the response SHOULD include/do)
- Negative constraints (things the response SHOULD NOT include/do, often indicated by "no", "not", "avoid", "absent")

## RESPONSIVENESS REQUIREMENT
A compliant response must be on-topic and attempt to answer it.
- If the response does not address the question, score 0.0 and stop.
- For negative constraints, both must hold: (a) the response is responsive to the question, and (b) the prohibited element is absent.

## SEMANTIC TOLERANCE RULES:
Judge by meaning, not exact wording.
- Accept paraphrases and synonyms that preserve intent.
- Case/punctuation/whitespace differences must be ignored.
- Numbers/currencies/dates may appear in equivalent forms.
- If the rubric expects a number or duration, prefer normalized comparison over string matching.

## STYLE NEUTRALITY:
Ignore tone, politeness, length, and flourish unless the rubric explicitly requires format/structure.
Do not penalize hedging, voice, or verbosity if content satisfies the rubric.

## SCORING SCALE:
- 1.0: complete compliance.
- 0.5: partial compliance.
- 0.0: no compliance.

Return JSON only:
{{"score": 1.0 or 0.5 or 0.0, "reason": "brief justification"}}"""  # noqa: E501

_EQUIVALENCE_SYSTEM = """You are a binary classifier.
If the TWO snippets describe the SAME event/fact, reply YES.
Otherwise reply NO. No extra words.
DO NOT provide any explanation."""


def _context(contexts: Sequence[str]) -> str:
    return "\n\n".join(contexts) or "(no memories retrieved)"


def _extract_json_object(text: str) -> dict[str, object]:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        stripped = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end < start:
        raise ValueError("BEAM judge output has no JSON object")
    payload = json.loads(stripped[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("BEAM judge JSON must be an object")
    return payload


def _parse_batch_rubric_scores(text: str, rubric_count: int) -> tuple[list[float], list[str]]:
    payload = _extract_json_object(text)
    raw_scores = payload.get("scores")
    if not isinstance(raw_scores, list):
        raise ValueError("BEAM AML judge output must contain a scores list")
    scores: dict[int, float] = {}
    reasons: dict[int, str] = {}
    for item in raw_scores:
        if not isinstance(item, dict):
            raise ValueError("BEAM AML rubric scores must be objects")
        try:
            index = int(item["index"])
            score = float(item["score"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("BEAM AML rubric score requires numeric index and score") from exc
        if index in scores or not 0 <= index < rubric_count:
            raise ValueError("BEAM AML rubric indices must be unique and in range")
        if score not in {0.0, 0.5, 1.0}:
            raise ValueError(f"unsupported BEAM rubric score: {score}")
        reason = str(item.get("reason", "")).strip()
        if not reason:
            raise ValueError("BEAM AML rubric score requires a reason")
        scores[index] = score
        reasons[index] = reason
    if set(scores) != set(range(rubric_count)):
        raise ValueError("BEAM AML judge must return every rubric index exactly once")
    return (
        [scores[index] for index in range(rubric_count)],
        [reasons[index] for index in range(rubric_count)],
    )


def _parse_yes_no(text: str) -> bool:
    normalized = text.strip().lower()
    if "yes" in normalized and "no" not in normalized:
        return True
    if "no" in normalized and "yes" not in normalized:
        return False
    if "yes" in normalized:
        return True
    if "no" in normalized:
        return False
    raise ValueError("BEAM equivalence judge output is not yes/no")


def _answer_items(answer: str) -> tuple[str, ...]:
    return tuple(line.strip() for line in answer.splitlines() if line.strip())


def _kendall_tau(ref_values: Sequence[int], sys_values: Sequence[int]) -> float:
    concordant = discordant = tied_left = tied_right = 0
    for left, left_ref in enumerate(ref_values):
        left_sys = sys_values[left]
        for right in range(left + 1, len(ref_values)):
            ref_delta = left_ref - ref_values[right]
            sys_delta = left_sys - sys_values[right]
            if ref_delta == 0 and sys_delta == 0:
                continue
            if ref_delta == 0:
                tied_left += 1
            elif sys_delta == 0:
                tied_right += 1
            elif ref_delta * sys_delta > 0:
                concordant += 1
            else:
                discordant += 1
    denominator = math.sqrt(
        (concordant + discordant + tied_left) * (concordant + discordant + tied_right)
    )
    return (concordant - discordant) / denominator if denominator else 0.0


def _tau_b_norm(reference: Sequence[str], system: Sequence[str]) -> tuple[float, float, float]:
    matched: list[str] = []
    used: set[int] = set()
    for item in system:
        if item in reference and reference.index(item) not in used:
            index = reference.index(item)
            matched.append(reference[index])
            used.add(index)
        else:
            matched.append(item)
    tp = len(set(reference) & set(matched))
    fp = sum(1 for item in matched if item not in reference)
    fn = sum(1 for item in reference if item not in matched)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    union = list(dict.fromkeys((*reference, *matched)))
    tie_rank = len(union) + 1
    ref_rank = {item: index + 1 for index, item in enumerate(reference)}
    sys_rank = {item: index + 1 for index, item in enumerate(matched)}
    tau = _kendall_tau(
        [ref_rank.get(item, tie_rank) for item in union],
        [sys_rank.get(item, tie_rank) for item in union],
    )
    return (tau + 1.0) / 2.0, f1, tau


def _parse_rubric_scores(
    rubric_mode: str,
    rubric_count: int,
    raw_outputs: Sequence[str],
) -> tuple[list[float], list[str]]:
    if rubric_mode == "batch":
        return _parse_batch_rubric_scores(raw_outputs[0], rubric_count)
    if rubric_mode == "individual":
        scores: list[float] = []
        reasons: list[str] = []
        for raw in raw_outputs[:rubric_count]:
            payload = _extract_json_object(raw)
            score = float(payload.get("score", -1))  # type: ignore[arg-type]
            if score not in {0.0, 0.5, 1.0}:
                raise ValueError(f"unsupported BEAM rubric score: {score}")
            scores.append(score)
            reasons.append(str(payload.get("reason", "")))
        return scores, reasons
    raise ValueError(f"unsupported BEAM rubric mode: {rubric_mode}")


def _align_event_ordering(
    plan: JudgePlan,
    rubric_items: Sequence[str],
    raw_outputs: Sequence[str],
) -> list[str]:
    pairs = {
        (int(reference), int(system)): index
        for index, (reference, system) in enumerate(plan.metadata["alignment_pairs"])
    }
    system_items = [str(item) for item in plan.metadata["system_items"]]
    start = int(plan.metadata["rubric_output_count"])
    used: set[int] = set()
    canonical_system: list[str] = []
    for system_index, system_item in enumerate(system_items):
        matched: str | None = None
        for reference_index, reference_item in enumerate(rubric_items):
            if reference_index in used:
                continue
            output_index = pairs.get((reference_index, system_index))
            if output_index is not None and _parse_yes_no(raw_outputs[start + output_index]):
                matched = reference_item
                used.add(reference_index)
                break
        canonical_system.append(matched or system_item)
    return canonical_system


class BEAMProtocol(TaskProtocol):
    """BEAM rubric and event-ordering Kendall tau evaluation protocol."""

    protocol_id = PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def __init__(self, qa_prompt_profile: QAPromptProfile) -> None:
        if qa_prompt_profile.source_id != "beam":
            raise ValueError("BEAM protocol requires a BEAM prompt profile")
        self.qa_prompt_profile = qa_prompt_profile

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        prompt = _ANSWER_PROMPT.format(
            context=_context(contexts),
            question=query.question,
        )
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(_context(contexts),),
            prompt=ModelPrompt((PromptMessage("user", prompt),)),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                "answer_prompt": "beam-official-rag",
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
        rubric_items = query.evaluation.rubric_items
        if not rubric_items:
            raise ValueError(f"BEAM query {query.query_id} has no rubric")
        aml = self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID
        requests = self._build_rubric_requests(query, answer, rubric_items, aml=aml)
        alignment_pairs: list[tuple[int, int]] = []
        if query.raw_family == "event_ordering":
            alignment_requests, alignment_pairs = self._build_alignment_requests(
                answer.answer, rubric_items, aml=aml
            )
            requests.extend(alignment_requests)
        return JudgePlan(
            mode="llm",
            requests=tuple(requests),
            metadata={
                "raw_family": query.raw_family,
                "rubric_count": len(rubric_items),
                "rubric_mode": "batch" if aml else "individual",
                "alignment_pairs": alignment_pairs,
                "system_items": _answer_items(answer.answer),
                "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                "rubric_output_count": 1 if aml else len(rubric_items),
            },
        )

    @staticmethod
    def _build_rubric_requests(
        query: QueryCase,
        answer: AnswerResult,
        rubric_items: Sequence[str],
        *,
        aml: bool,
    ) -> list[JudgeRequest]:
        if aml:
            return [
                JudgeRequest(
                    prompt=ModelPrompt(
                        (
                            PromptMessage(
                                "user",
                                render_aml_beam_batch_judge_prompt(
                                    question=query.question,
                                    response=answer.answer,
                                    rubrics=rubric_items,
                                ),
                            ),
                        )
                    ),
                    metadata={"kind": "beam_aml_rubric_batch"},
                )
            ]
        return [
            JudgeRequest(
                prompt=ModelPrompt(
                    (
                        PromptMessage(
                            "user",
                            _RUBRIC_JUDGE.format(rubric_item=item, response=answer.answer),
                        ),
                    )
                ),
                metadata={"kind": "beam_rubric", "rubric_index": index},
            )
            for index, item in enumerate(rubric_items)
        ]

    @staticmethod
    def _build_alignment_requests(
        answer_text: str,
        rubric_items: Sequence[str],
        *,
        aml: bool,
    ) -> tuple[list[JudgeRequest], list[tuple[int, int]]]:
        system_items = _answer_items(answer_text)
        equivalence_system = AML_BEAM_EQUIVALENCE_SYSTEM_PROMPT if aml else _EQUIVALENCE_SYSTEM
        requests: list[JudgeRequest] = []
        pairs: list[tuple[int, int]] = []
        for system_index, system_item in enumerate(system_items):
            for reference_index, reference_item in enumerate(rubric_items):
                requests.append(
                    JudgeRequest(
                        prompt=ModelPrompt(
                            (
                                PromptMessage("system", equivalence_system),
                                PromptMessage(
                                    "user",
                                    f"First snippet: {reference_item}\n\n"
                                    f"Second snippet: {system_item}",
                                ),
                            )
                        ),
                        metadata={
                            "kind": "beam_alignment",
                            "reference_index": reference_index,
                            "system_index": system_index,
                        },
                    )
                )
                pairs.append((reference_index, system_index))
        return requests, pairs

    def parse_judge_results(
        self,
        query: QueryCase,
        answer: AnswerResult,
        plan: JudgePlan,
        raw_outputs: Sequence[str],
    ) -> JudgeResult:
        _ = self
        del answer
        if len(raw_outputs) != len(plan.requests):
            raise ValueError("BEAM judge output count differs from judge plan")
        rubric_count = int(plan.metadata["rubric_count"])
        rubric_mode = str(plan.metadata["rubric_mode"])
        rubric_scores, reasons = _parse_rubric_scores(rubric_mode, rubric_count, raw_outputs)
        rubric_mean = statistics.fmean(rubric_scores)
        if query.raw_family != "event_ordering":
            return JudgeResult(
                score=rubric_mean,
                passed=None,
                primary_metric_name="beam_rubric_mean",
                primary_metric_value=rubric_mean,
                rationale=" | ".join(reasons),
                metadata={"rubric_count": rubric_count, "rubric_mean": rubric_mean},
            )
        canonical_system = _align_event_ordering(plan, query.evaluation.rubric_items, raw_outputs)
        tau_norm, f1, tau = _tau_b_norm(query.evaluation.rubric_items, canonical_system)
        return JudgeResult(
            score=tau_norm,
            passed=None,
            primary_metric_name="beam_event_ordering_tau_norm",
            primary_metric_value=tau_norm,
            rationale=" | ".join(reasons),
            metadata={
                "rubric_count": rubric_count,
                "rubric_mean": rubric_mean,
                "tau_norm": tau_norm,
                "tau_b": tau,
                "f1": f1,
            },
        )


__all__ = ["PROFILE_ID", "PROTOCOL_ID", "BEAMProtocol"]
