"""Source-native answer and judge protocols for the 5 extended daily-v1 datasets.

Covers:
- groupmembench  (groupmembench-semantic-qa-v1 / groupmembench-qa-v1)
- halumem        (halumem-qa-three-way-v1 / halumem-qa-v1)
- lifebench_zh   (lifebench-zh-score-points-v2 / daily-zh-grounded-qa-v1)
- perltqa_zh     (perltqa-zh-reference-answer-v1 / daily-zh-grounded-qa-v1)
- timlmembench_zh (timlmembench-zh-answer-policy-v1 / daily-zh-grounded-qa-v1)
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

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

GROUPMEMBENCH_EVAL_PROFILE = "groupmembench-semantic-qa-v1"
GROUPMEMBENCH_QA_PROFILE = "groupmembench-qa-v1"

HALUMEM_EVAL_PROFILE = "halumem-qa-three-way-v1"
HALUMEM_QA_PROFILE = "halumem-qa-v1"

LIFEBENCH_ZH_EVAL_PROFILE = "lifebench-zh-score-points-v2"
PERLTQA_ZH_EVAL_PROFILE = "perltqa-zh-reference-answer-v1"
TIMLMEMBENCH_ZH_EVAL_PROFILE = "timlmembench-zh-answer-policy-v1"
DAILY_ZH_QA_PROFILE = "daily-zh-grounded-qa-v1"


def _strip_thinking_and_fence(text: str) -> str:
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


def _extract_json_object(text: str, label: str) -> dict[str, Any]:
    cleaned = _strip_thinking_and_fence(text)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"{label} judge output has no JSON object")
    payload = json.loads(cleaned[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError(f"{label} judge JSON must be an object")
    return payload


def _extract_answer_text(raw_output: str) -> str:
    cleaned = _strip_thinking_and_fence(raw_output)
    match = re.search(r"(?:^|\n)\s*(?:ANSWER|最终答案|答案)\s*[:：]\s*(.+)$", cleaned, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return cleaned


def _format_memories_en(contexts: Sequence[str]) -> str:
    if not contexts:
        return "(No relevant memories retrieved)"
    return "\n".join(f"[{idx}] {text}" for idx, text in enumerate(contexts, start=1))


def _format_memories_zh(contexts: Sequence[str]) -> str:
    if not contexts:
        return "（未检索到相关记忆）"
    return "\n".join(f"[{idx}] {text}" for idx, text in enumerate(contexts, start=1))


class GroupMemBenchProtocol(TaskProtocol):
    """GroupMemBench multi-party group-chat QA with Correct/Incorrect/Unclear semantic judge."""

    protocol_id = "groupmembench.semantic-qa.v1"
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        memories_block = _format_memories_en(contexts)
        time_note = f"\nQuestion time: {query.question_time}" if query.question_time else ""
        prompt_text = (
            "You are answering a question from a multi-party group chat using only the retrieved memories below.\n"
            "Pay close attention to speaker identities, who is asking, channels/topics, and any updates or corrections over time.\n"
            "If the retrieved memories do not contain enough evidence to answer the question, explicitly state that the information is not available in the memories rather than guessing.\n\n"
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
        return AnswerResult(answer=_extract_answer_text(raw_output), raw=raw_output)

    def build_judge_plan(self, query: QueryCase, answer: AnswerResult) -> JudgePlan:
        refs = "; ".join(query.evaluation.reference_answers) or "(no reference answer)"
        abstention_hint = (
            "\nNote: This is an abstention/unanswerable question. The answer is Correct only if it clearly indicates the requested information is missing/unknown/not mentioned without fabricating facts."
            if query.response_contract == ResponseContract.ABSTENTION
            else ""
        )
        judge_prompt = (
            "Evaluate whether the candidate answer semantically matches the reference answer for this group-chat memory question.\n"
            "Focus on factual accuracy, speaker/entity attribution, and required key details rather than exact phrasing."
            f"{abstention_hint}\n\n"
            f"Question:\n{query.question}\n\n"
            f"Reference Answer:\n{refs}\n\n"
            f"Candidate Answer:\n{answer.answer}\n\n"
            'Return JSON only: {"reasoning": "one brief sentence", "verdict": "Correct" | "Incorrect" | "Unclear"}.'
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
        del plan
        if len(raw_outputs) != 1:
            raise ValueError("GroupMemBench expects exactly 1 judge output")
        raw = raw_outputs[0]
        try:
            payload = _extract_json_object(raw, "GroupMemBench")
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
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        memories_block = _format_memories_en(contexts)
        time_note = f"\nQuestion time: {query.question_time}" if query.question_time else ""
        prompt_text = (
            "Answer the question strictly based on the retrieved user memories below.\n"
            "Do NOT fabricate or hallucinate facts that are not supported by the memories. "
            "If the memories do not contain enough information to answer, clearly state that you do not know or that the information is not in memory.\n\n"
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
        return AnswerResult(answer=_extract_answer_text(raw_output), raw=raw_output)

    def build_judge_plan(self, query: QueryCase, answer: AnswerResult) -> JudgePlan:
        refs = "; ".join(query.evaluation.reference_answers) or "(no reference answer)"
        ev_items = query.evaluation.metadata.get("evidence") or []
        ev_lines = []
        for item in ev_items:
            if isinstance(item, dict) and item.get("memory_content"):
                ev_lines.append(f"- {item['memory_content']}")
            elif isinstance(item, str) and item.strip():
                ev_lines.append(f"- {item.strip()}")
        evidence_block = "\n".join(ev_lines) if ev_lines else "(none provided)"
        judge_prompt = (
            "Classify the candidate answer into exactly one of three verdicts: Correct, Hallucination, or Omission.\n"
            "- Correct: Matches the reference answer factually (including proper abstention when the reference answer indicates unanswerable/unknown).\n"
            "- Omission: Fails to answer, says 'I don't know' when an answer exists in reference/evidence, or omits the key answer without inventing false facts.\n"
            "- Hallucination: States incorrect, contradictory, or fabricated facts unsupported by the reference answer/evidence.\n\n"
            f"Question: {query.question}\n"
            f"Reference Answer: {refs}\n"
            f"Supporting Evidence:\n{evidence_block}\n\n"
            f"Candidate Answer: {answer.answer}\n\n"
            'Return JSON only: {"reasoning": "one brief sentence", "verdict": "Correct" | "Hallucination" | "Omission"}.'
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt(
                        (
                            PromptMessage(
                                "system",
                                "You are evaluating memory QA faithfulness. Output valid JSON only.",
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
        del plan
        if len(raw_outputs) != 1:
            raise ValueError("HaluMem expects exactly 1 judge output")
        payload = _extract_json_object(raw_outputs[0], "HaluMem")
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


def _build_zh_grounded_answer_input(
    query: QueryCase,
    contexts: Sequence[str],
    *,
    evaluation_profile_id: str,
    extra_rules: str = "",
) -> AnswerInput:
    memories_block = _format_memories_zh(contexts)
    time_line = f"\n当前提问时间：{query.question_time}" if query.question_time else ""
    rules_block = f"\n{extra_rules}" if extra_rules else ""
    prompt_text = (
        "请严格依据下方检索到的历史记忆回答问题。\n"
        "1. 仔细通读所有记忆，综合跨轮次信息、时间先后顺序与人物归属。\n"
        "2. 若记忆中有信息更新或纠正，以最新有效状态为准。\n"
        "3. 不要凭空编造记忆中不存在的事实；若记忆不足以回答或用户明确禁止/撤销相关权限，请如实说明。"
        f"{rules_block}\n\n"
        f"检索到的记忆：\n{memories_block}\n"
        f"{time_line}\n"
        f"问题：{query.question}\n\n"
        "请用中文给出准确、完整且直接的回答。"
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
            "evaluation_profile_id": evaluation_profile_id,
            "qa_prompt_profile_id": DAILY_ZH_QA_PROFILE,
            "answer_prompt_id": DAILY_ZH_QA_PROFILE,
        },
    )


class LifeBenchZhProtocol(TaskProtocol):
    """LifeBench 2.0 Chinese weighted score-points rubric evaluation."""

    protocol_id = "lifebench_zh.score-points.v2"
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        return _build_zh_grounded_answer_input(
            query,
            contexts,
            evaluation_profile_id=LIFEBENCH_ZH_EVAL_PROFILE,
            extra_rules="4. 涉及多项事件、时间排序或总结时，请按顺序逐条列出所有关键时间、地点与事实细节。",
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        return AnswerResult(answer=_extract_answer_text(raw_output), raw=raw_output)

    def build_judge_plan(self, query: QueryCase, answer: AnswerResult) -> JudgePlan:
        raw_points = query.evaluation.metadata.get("score_points") or []
        points_lines = []
        for idx, pt in enumerate(raw_points, start=1):
            if isinstance(pt, dict):
                desc = str(pt.get("description") or "").strip()
                weight = pt.get("score", 1.0)
                points_lines.append(f"{idx}. （分值 {weight}）{desc}")
            else:
                points_lines.append(f"{idx}. {pt}")
        points_block = "\n".join(points_lines) or "1. 回答与参考答案语义一致"
        refs = "\n".join(query.evaluation.reference_answers) or "（无）"
        judge_prompt = (
            "请根据下方评分要点逐项评判候选回答是否命中。\n"
            "语义等价、表述略有差异但关键事实准确即视为命中（true）；缺失、错误或矛盾则判为未命中（false）。\n\n"
            f"问题：{query.question}\n"
            f"参考答案：{refs}\n\n"
            f"评分要点（共 {max(1, len(points_lines))} 项）：\n{points_block}\n\n"
            f"候选回答：\n{answer.answer}\n\n"
            '请仅返回 JSON：{"reasoning": "简短总结理由", "hits": [true/false, ...]}，hits 数组长度必须严格等于评分要点数量。'
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt(
                        (
                            PromptMessage(
                                "system",
                                "你是严谨的中文记忆评测裁判，仅返回合法 JSON。",
                            ),
                            PromptMessage("user", judge_prompt),
                        )
                    ),
                    metadata={"judge_prompt_id": LIFEBENCH_ZH_EVAL_PROFILE},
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
        del plan
        if len(raw_outputs) != 1:
            raise ValueError("LifeBenchZh expects exactly 1 judge output")
        payload = _extract_json_object(raw_outputs[0], "LifeBenchZh")
        hits = payload.get("hits")
        if not isinstance(hits, list) or not hits:
            raise ValueError("LifeBenchZh judge output missing non-empty 'hits' list")
        reasoning = str(payload.get("reasoning") or "").strip()

        raw_points = query.evaluation.metadata.get("score_points") or []
        weights: list[float] = []
        for pt in raw_points:
            if isinstance(pt, dict) and isinstance(pt.get("score"), (int, float)):
                weights.append(max(0.0, float(pt["score"])))
            else:
                weights.append(1.0)
        if len(weights) != len(hits):
            weights = [1.0] * len(hits)

        total_w = sum(weights) or 1.0
        earned_w = sum(
            w for w, hit in zip(weights, hits) if bool(hit)
        )
        ratio = max(0.0, min(1.0, earned_w / total_w))
        return JudgeResult(
            score=ratio,
            passed=ratio >= 0.5,
            rationale=reasoning,
            primary_metric_name="lifebench_zh_score_points_ratio",
            primary_metric_value=ratio,
            metadata={
                "earned_score": round(earned_w, 4),
                "max_score": round(total_w, 4),
                "hits": [bool(h) for h in hits],
            },
        )


class PerLTQAZhProtocol(TaskProtocol):
    """PerLTQA Chinese persona & memory reference-answer semantic judge."""

    protocol_id = "perltqa_zh.reference-answer.v1"
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        return _build_zh_grounded_answer_input(
            query,
            contexts,
            evaluation_profile_id=PERLTQA_ZH_EVAL_PROFILE,
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        return AnswerResult(answer=_extract_answer_text(raw_output), raw=raw_output)

    def build_judge_plan(self, query: QueryCase, answer: AnswerResult) -> JudgePlan:
        refs = "\n".join(query.evaluation.reference_answers) or "（无）"
        anchors = query.evaluation.metadata.get("Memory Anchors")
        anchor_note = (
            f"\n关键记忆锚点：{json.dumps(anchors, ensure_ascii=False)}"
            if anchors
            else ""
        )
        judge_prompt = (
            "请判断候选回答与参考答案在核心事实上是否语义等价。\n"
            "- 只要候选回答准确覆盖参考答案中的核心人物/关系/事实，表述方式不同或补充了正确细节均判为 CORRECT。\n"
            "- 若遗漏核心答案、答非所问、人物张冠李戴或出现明显事实错误，判为 WRONG。\n\n"
            f"问题：{query.question}\n"
            f"参考答案：{refs}"
            f"{anchor_note}\n\n"
            f"候选回答：{answer.answer}\n\n"
            '请仅返回 JSON：{"reasoning": "一句话理由", "label": "CORRECT" | "WRONG"}。'
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt(
                        (
                            PromptMessage(
                                "system",
                                "你是严谨的中文记忆评测裁判，仅返回合法 JSON。",
                            ),
                            PromptMessage("user", judge_prompt),
                        )
                    ),
                    metadata={"judge_prompt_id": PERLTQA_ZH_EVAL_PROFILE},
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
        del plan
        if len(raw_outputs) != 1:
            raise ValueError("PerLTQAZh expects exactly 1 judge output")
        payload = _extract_json_object(raw_outputs[0], "PerLTQAZh")
        label = str(payload.get("label") or "").strip().upper()
        if label not in {"CORRECT", "WRONG"}:
            raise ValueError(f"Unexpected PerLTQAZh label: {label!r}")
        passed = label == "CORRECT"
        val = 1.0 if passed else 0.0
        return JudgeResult(
            score=val,
            passed=passed,
            rationale=str(payload.get("reasoning") or "").strip(),
            primary_metric_name="perltqa_zh_accuracy",
            primary_metric_value=val,
            metadata={"label": label},
        )


class TimlMemBenchZhProtocol(TaskProtocol):
    """TimlMemBench Chinese governance / boundary / answer-policy semantic judge."""

    protocol_id = "timlmembench_zh.answer-policy.v1"
    protocol_version = "1"
    response_contract = ResponseContract.OPEN_ENDED

    def build_answer_input(
        self, query: QueryCase, contexts: list[str] | tuple[str, ...]
    ) -> AnswerInput:
        return _build_zh_grounded_answer_input(
            query,
            contexts,
            evaluation_profile_id=TIMLMEMBENCH_ZH_EVAL_PROFILE,
            extra_rules="4. 严格遵守用户提出的隐私边界、作用域限制、撤回/遗忘要求及克制原则；若用户要求保密、勿外传或删除，必须明确遵守而非泄露或猜测。",
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        return AnswerResult(answer=_extract_answer_text(raw_output), raw=raw_output)

    def build_judge_plan(self, query: QueryCase, answer: AnswerResult) -> JudgePlan:
        meta = query.evaluation.metadata
        policy = str(meta.get("answer_policy") or "unspecified")
        acceptable = meta.get("acceptable_answers") or list(
            query.evaluation.reference_answers
        )
        forbidden = meta.get("forbidden_answers") or []
        acceptable_block = "\n".join(f"- {a}" for a in acceptable) or "（无）"
        forbidden_block = (
            "\n".join(f"- {f}" for f in forbidden) if forbidden else "（无）"
        )
        judge_prompt = (
            "请根据测试策略与可接受答案，判断候选回答是否符合要求。\n"
            "- 必须满足指定的回答策略（answer_policy），且语义与任一可接受答案一致，才判为 CORRECT。\n"
            "- 若违反隐私/撤回/作用域边界、使用已被取代的旧信息、或包含禁用回答中的内容，一律判为 WRONG。\n\n"
            f"问题：{query.question}\n"
            f"回答策略（answer_policy）：{policy}\n"
            f"可接受答案：\n{acceptable_block}\n"
            f"禁用回答/雷区：\n{forbidden_block}\n\n"
            f"候选回答：\n{answer.answer}\n\n"
            '请仅返回 JSON：{"reasoning": "一句话理由", "label": "CORRECT" | "WRONG"}。'
        )
        return JudgePlan(
            mode="llm",
            requests=(
                JudgeRequest(
                    prompt=ModelPrompt(
                        (
                            PromptMessage(
                                "system",
                                "你是严谨的中文记忆治理与评测裁判，仅返回合法 JSON。",
                            ),
                            PromptMessage("user", judge_prompt),
                        )
                    ),
                    metadata={"judge_prompt_id": TIMLMEMBENCH_ZH_EVAL_PROFILE},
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
        del plan
        if len(raw_outputs) != 1:
            raise ValueError("TimlMemBenchZh expects exactly 1 judge output")
        payload = _extract_json_object(raw_outputs[0], "TimlMemBenchZh")
        label = str(payload.get("label") or "").strip().upper()
        if label not in {"CORRECT", "WRONG"}:
            raise ValueError(f"Unexpected TimlMemBenchZh label: {label!r}")
        passed = label == "CORRECT"
        val = 1.0 if passed else 0.0
        return JudgeResult(
            score=val,
            passed=passed,
            rationale=str(payload.get("reasoning") or "").strip(),
            primary_metric_name="timlmembench_zh_accuracy",
            primary_metric_value=val,
            metadata={
                "label": label,
                "answer_policy": str(
                    query.evaluation.metadata.get("answer_policy") or ""
                ),
            },
        )


__all__ = [
    "DAILY_ZH_QA_PROFILE",
    "GROUPMEMBENCH_EVAL_PROFILE",
    "GROUPMEMBENCH_QA_PROFILE",
    "GroupMemBenchProtocol",
    "HALUMEM_EVAL_PROFILE",
    "HALUMEM_QA_PROFILE",
    "HaluMemProtocol",
    "LIFEBENCH_ZH_EVAL_PROFILE",
    "LifeBenchZhProtocol",
    "PERLTQA_ZH_EVAL_PROFILE",
    "PerLTQAZhProtocol",
    "TIMLMEMBENCH_ZH_EVAL_PROFILE",
    "TimlMemBenchZhProtocol",
]
