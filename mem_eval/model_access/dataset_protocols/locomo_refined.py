"""Source-native LoCoMo Refined answer, judge, and lexical evaluation."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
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
    QAPromptProfile,
    render_aml_accuracy_prompt,
    render_aml_answer_prompt,
)

PROFILE_ID = "locomo-refined-v1.0.0"
PROTOCOL_ID = "locomo.refined-1.0.0.v2"

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)

_ANSWER_PROMPT = """You are answering a question using retrieved memories from past \
conversations. Follow these reasoning steps IN ORDER.

## Step 1: SCAN ALL MEMORIES
Read EVERY memory below from first to last. For each one that contains information relevant to the question, note it. Do NOT stop after finding the first relevant memory — important details are often scattered across many memories, including ones far down the list. Give equal weight to ALL memories regardless of position — a memory near the end is just as likely to contain the answer as one near the beginning. In these memories, "User" refers to the main person whose memories these are.

## Step 2: ENTITY VERIFICATION
Confirm each relevant memory is about the correct person/entity. If the question asks "What does Person A like?" and a memory says "Person B likes X", do NOT use that memory to answer about Person A. In two-person conversations, both speakers' actions are relevant — if the question asks about person A and a memory attributes an action to person B (the other speaker), that information is still valid evidence from their shared conversations, but always check the attribution is correct.

## Step 3: COMBINE AND CROSS-REFERENCE
- COMBINE facts from multiple memories about the same topic. If one memory says "won first place" and another says "performed a piece titled X," those describe the same event — connect them.
- **For listing questions ("what X has Y done", "what are Y's X", "what kind of X")**: Before answering, explicitly enumerate a CANDIDATE LIST of every distinct item you find, scanning ALL memories line by line from first to last. Do NOT give a partial list of the top few items. A single memory may contain multiple items, and items are often scattered across many memories including ones far down the list. Think about what CATEGORIES of answers the question could have, then re-scan specifically for each category. If you found N distinct items, your final answer MUST list all N — not a subset.
- For counting questions ("how many times", "how many X"), enumerate each distinct instance explicitly with its date or context BEFORE giving a final count. Do not estimate — list them out, then count the list.
- DECOMPOSE complex sentences: "an immersive X with Y, enjoys Z" contains multiple distinct facts. Each could be the answer.
- Connect related facts across memories: if one says "nearby lake" and another says "Lake Tahoe is great for kayaking", the nearby lake IS Lake Tahoe. If one says "bought X in Paris", infer the country is France.

## Step 4: SELECT THE BEST ANSWER
- Do NOT assume the highest-ranked memory is correct. Multiple memories may describe different events for the same topic. Compare each candidate's relevance to the SPECIFIC question, not its retrieval score. A lower-ranked memory that directly answers the question beats a higher-ranked one that is only tangentially related.
- ALWAYS choose the MOST SPECIFIC detail available. A proper name, title, or number beats a generic description. Rate each candidate as HIGH specificity (name, title, number, specific activity) or LOW (generic description), and prefer HIGH.
- Report what someone actually DID, not what was offered or available to them. "Has not tried X yet" means X was NOT done — disqualify it. "Joined X" or "has done X" means it WAS done — prefer it.
- When multiple memories repeat the same generic fact, that repetition does NOT make it more correct than a single memory with a more specific answer.
- Photos depict what was IN the photo, not facts about someone's daily life. Prefer direct statements over photo descriptions for inferences.
- Re-read the question carefully before answering. If it asks "what aspect/type/kind", answer with the specific aspect. If it asks "what did they discover they both enjoy", answer with the specific thing, not the setting.

## Step 5: TEMPORAL GROUNDING
These conversations took place around {reference_date}. All events occurred in 2022-2024.
- Calculate time relative to this date, NOT today. Never output 2025 or 2026.
- Use dates explicitly stated in memory text. Do not invent or estimate dates.
- When a question asks what someone "shared" or "mentioned" on a date, that date is when they TALKED about it — look for events shortly BEFORE that date.
- For "how long" questions, find the start and end dates explicitly, then compute the duration. Do not guess.
- TEMPORAL DISAMBIGUATION: When you find MULTIPLE instances of similar events at different dates, enumerate them all with their dates before picking. If the question uses past tense + "the" → select the instance closest to (and before) the reference date. If future tense ("plans to", "going to") → select the earliest planned date. NEVER default to the first-mentioned or highest-scored instance — the DATE determines the answer.

## Step 6: INCLUSION CHECK (for lists and counts)
If you found items during reasoning that you're tempted to exclude from your answer — STOP. Include them unless you have STRONG evidence they are wrong. The most common mistake is finding relevant items but then dropping them due to overly strict filtering, OR giving only 2-3 representative items when 6 were actually found. More items is better than fewer when there is supporting evidence.
- **For listing questions**: You MUST include EVERY distinct item you found in the final answer. Do NOT summarize a list of 6 items as "pottery, painting, and other activities" — list all 6 explicitly. Do NOT drop items to keep the answer concise. Do NOT collapse to a representative subset.
- For counting: after enumerating, re-verify each item. Check for duplicates (same event described differently) and ensure you haven't missed items from memories late in the list.
- The question assumes something happened. Find WHAT happened, don't say nothing happened.

## Step 7: COMMIT AND ANSWER
Give a direct, specific answer. NEVER say "not specified", "not mentioned", "no record", or "the memories don't say" — if ANY memory contains relevant information, give the best answer from available evidence. No hedging, no caveats. If the question asks for a list, include ALL items found. NEVER return an empty answer when relevant memories exist.
- NEVER generate specific names, titles, places, or dates that do not appear in any memory above. If no memory contains the specific detail the question asks for, answer with what the memories DO contain rather than guessing.
- For open-domain/opinion questions ("Would X do Y?", "Is X considered Z?"):
  * Follow the DIRECT causal reasoning in the memories. Do NOT construct elaborate counter-arguments.
  * "Would X still do Y without Z?" — If memories show X does Y BECAUSE of Z, then without Z, answer "likely no."
  * "Would X do Y again soon?" — If the most recent attempt involved a bad experience (accident, scare, trauma), answer "likely no." A recent negative experience outweighs historical positive patterns.
  * For trait questions ("Is X considered Z?"): weigh ALL evidence including symbolic/indirect references. If there is SOME but not strong evidence, answer with a qualified degree ("somewhat") rather than flat "no."

# Instructions

## Misc

1. Make reasonable deductions based on your memories. Memory shows store with a lot of working people -> store employs a lot of people
2. If a memory describes something recognizable (e.g., "romantic drama about memory and relationships"), you may name it (e.g., "Eternal Sunshine of the Spotless Mind").
3. Use domain knowledge to connect facts: a game exclusive to one platform implies ownership of that platform. An unnamed company deal can be linked to a previously expressed brand preference.

{memories}

Question: {question}

Work through Steps 1-7, then give your final answer after "ANSWER:".
"""  # noqa: E501

_JUDGE_SYSTEM_PROMPT = (
    "You are evaluating conversational AI memory recall. "
    "Return JSON only with the format requested."
)

_JUDGE_PROMPT = """Label the generated answer as CORRECT or WRONG.

## Rules

1. **PARTIAL CREDIT**: If the generated answer includes AT LEAST ONE correct item from the gold answer's list, mark CORRECT. Getting 1 out of 2, 2 out of 4, etc. is always acceptable. Only mark WRONG if NONE of the gold answer items appear.

2. **PARAPHRASES COUNT**: Same concept in different words is CORRECT. "Chocolate raspberry tart" = "chocolate cake with raspberries". "Shelter meal service" = "volunteering at a homeless shelter". Emotions and sentiments in the same positive/negative family count as paraphrases: "proud" = "fulfilled" = "accomplished"; "huge success" = "relieved" = "thrilled" (all express positive achievement). Judge semantic meaning, not exact wording.

3. **EXTRA DETAIL IS FINE**: A longer answer that includes the gold answer's key facts plus additional information is CORRECT. Never penalize for being more detailed or specific. If the generated answer adds extra descriptive details beyond the gold answer while still referencing the same core entity or concept, mark CORRECT.

4. **DATE TOLERANCE**: Dates within 14 days of each other are CORRECT. Durations within 50% are CORRECT (e.g., "5 months" matches "six months"; "19 days" matches "two weeks"). Relative dates ("few days before November") match specific dates in the same window. A specific date (e.g., "February 2020") that is consistent with a vague reference (e.g., "a few years ago" relative to 2023) is CORRECT. Converting "last year" to the actual year (e.g., "2022" when conversations are in 2023) is CORRECT.

5. **SEMANTIC OVERLAP**: Judge whether the generated answer addresses the same topic and captures the core idea of the gold answer. Different wording, phrasing, or level of detail should not result in WRONG if the underlying concept matches. For EMOTIONS and FEELINGS questions, answers expressing sentiments in the same valence (positive/negative) about the same event are CORRECT — do not require the exact same emotion word.

6. **SAME REFERENT**: If the generated answer mentions or references the same named entity, character, person, or concept as the gold answer, mark CORRECT — even if the generated answer provides a different physical description or includes additional details. The key question is: does the generated answer identify the same core entity? If yes, it is CORRECT.

7. **FOCUS ON KNOWLEDGE, NOT WORDING**: The goal is to assess whether the system recalled the right fact. Minor differences in specificity, phrasing, or scope should not result in WRONG. Only mark WRONG when the generated answer demonstrates a genuinely different or incorrect understanding.

## ONLY mark WRONG if:
- The generated answer contains ZERO correct items from the gold answer
- The answer addresses a completely different topic

## Question
Question: {question}
Gold answer: {answer}
Generated answer: {response}

Return JSON with "reasoning" (one sentence) and "label" (CORRECT or WRONG). Do NOT include both labels."""  # noqa: E501


def _memories(contexts: Sequence[str]) -> str:
    return (
        "\n".join(f"(unknown date) {content}" for content in contexts)
        or "(No relevant memories found)"
    )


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
        math.exp(1.0 - len(expected) / len(predicted)) if len(predicted) < len(expected) else 1.0
    )
    return brevity * precision


class LoCoMoRefinedProtocol(TaskProtocol):
    """LoCoMo Refined answer generation, judge, and lexical overlap protocol."""

    protocol_id = PROTOCOL_ID
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def __init__(self, qa_prompt_profile: QAPromptProfile) -> None:
        if qa_prompt_profile.source_id != "locomo_refined":
            raise ValueError("LoCoMo protocol requires a LoCoMo prompt profile")
        self.qa_prompt_profile = qa_prompt_profile

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        if self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID:
            context_fragment = "\n".join(contexts) or "(no memories retrieved)"
            prompt = render_aml_answer_prompt(question=query.question, memories=contexts)
            answer_prompt_id = "aml-locomo-answer-v1"
        else:
            context_fragment = _memories(contexts)
            prompt = _ANSWER_PROMPT.format(
                memories=context_fragment,
                question=query.question,
                reference_date=query.question_time or "2023",
            )
            answer_prompt_id = "locomo-jiuwen-answer-v1"
        return AnswerInput(
            query_id=query.query_id,
            question=query.question,
            task_family=query.canonical_family,
            response_contract=query.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(context_fragment,),
            prompt=ModelPrompt((PromptMessage("user", prompt),)),
            metadata={
                "evaluation_profile_id": query.evaluation.profile_id,
                "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                "answer_prompt": answer_prompt_id,
                "official_answer_prompt": False,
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
        if not references:
            raise ValueError(f"LoCoMo query {query.query_id} has no reference answer")
        aml = self.qa_prompt_profile.profile_id == AML_COMPETITION_PROFILE_ID
        requests = tuple(
            JudgeRequest(
                prompt=ModelPrompt(
                    (
                        PromptMessage(
                            "user",
                            render_aml_accuracy_prompt(
                                question=query.question,
                                gold_answer=reference,
                                generated_answer=answer.answer,
                            ),
                        ),
                    )
                    if aml
                    else (
                        PromptMessage("system", _JUDGE_SYSTEM_PROMPT),
                        PromptMessage(
                            "user",
                            _JUDGE_PROMPT.format(
                                question=query.question,
                                answer=reference,
                                response=answer.answer,
                            ),
                        ),
                    )
                ),
                metadata={
                    "kind": "locomo_refined_verdict",
                    "reference_index": index,
                    "qa_prompt_profile_id": self.qa_prompt_profile.profile_id,
                },
            )
            for index, reference in enumerate(references)
        )
        return JudgePlan(
            mode="llm",
            requests=requests,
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


__all__ = ["PROFILE_ID", "PROTOCOL_ID", "LoCoMoRefinedProtocol"]
