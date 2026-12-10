"""Registry and deterministic resolver for answer/judge/evaluate protocols."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from mem_eval.common.contracts.benchmark import QueryCase, ResponseContract, TaskFamily
from mem_eval.common.contracts.task_protocol import (
    AnswerInput,
    AnswerResult,
    JudgePlan,
    JudgeRequest,
    JudgeResult,
    ModelPrompt,
    PromptMessage,
    TaskBinding,
    TaskProtocol,
)
from mem_eval.model_access.dataset_protocols import DEFAULT_DATASET_PROTOCOL_RESOLVER


class TaskProtocolRegistryError(ValueError):
    """Protocol registration or resolution failed."""


class TaskProtocolRegistry:
    """In-memory registry of versioned ``TaskProtocol`` implementations."""

    def __init__(self) -> None:
        self._protocols: dict[str, TaskProtocol] = {}

    def register(self, protocol: TaskProtocol) -> None:
        if not isinstance(protocol, TaskProtocol):
            raise TaskProtocolRegistryError("protocol must implement TaskProtocol")
        protocol_id = protocol.protocol_id
        if not protocol_id.endswith(".v1"):
            raise TaskProtocolRegistryError("protocol id must end with .v1")
        if protocol_id in self._protocols:
            raise TaskProtocolRegistryError(f"task protocol already registered: {protocol_id}")
        self._protocols[protocol_id] = protocol

    def get(self, protocol_id: str) -> TaskProtocol:
        try:
            return self._protocols[protocol_id]
        except KeyError as exc:
            raise TaskProtocolRegistryError(f"unknown task protocol: {protocol_id}") from exc

    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._protocols))


class PromptedTaskProtocol(TaskProtocol):
    """Generic instruction-driven answer/judge protocol."""

    def __init__(
        self,
        protocol_id: str,
        response_contract: ResponseContract,
        answer_instruction: str,
        judge_instruction: str,
    ) -> None:
        if not answer_instruction.strip() or not judge_instruction.strip():
            raise TaskProtocolRegistryError("protocol instructions must be non-empty")
        self.protocol_id = protocol_id
        self.response_contract = response_contract
        self.answer_instruction = answer_instruction
        self.judge_instruction = judge_instruction

    @staticmethod
    def _context_text(contexts: Sequence[str]) -> str:
        return "\n\n".join(str(item) for item in contexts)

    def build_answer_input(
        self,
        query: QueryCase,
        contexts: Sequence[str],
    ) -> AnswerInput:
        return AnswerInput(
            query_id=query.query_id,
            question=self.answer_instruction + "\n\n" + query.question,
            task_family=query.canonical_family,
            response_contract=self.response_contract,
            contexts=tuple(contexts),
            rendered_context_fragments=(self._context_text(contexts),),
            prompt=ModelPrompt(
                (
                    PromptMessage(
                        "user",
                        self.answer_instruction
                        + "\n\nMemories:\n"
                        + self._context_text(contexts)
                        + "\n\nTask:\n"
                        + query.question,
                    ),
                )
            ),
            metadata={"protocol_id": self.protocol_id},
        )

    def parse_answer(self, raw_output: str) -> AnswerResult:
        _ = self
        return AnswerResult(answer=raw_output.strip(), raw=raw_output)

    def build_judge_plan(
        self,
        query: QueryCase,
        answer: AnswerResult,
    ) -> JudgePlan:
        reference = query.evaluation.primary_reference_answer
        prompt = ModelPrompt(
            (
                PromptMessage(
                    "user",
                    self.judge_instruction
                    + "\n\nQuestion:\n"
                    + query.question
                    + "\n\nExpected answer:\n"
                    + reference
                    + "\n\nModel answer:\n"
                    + answer.answer
                    + '\n\nReturn JSON: {"score": 0 or 1, "passed": true or false, '
                    + '"rationale": "brief reason"}',
                ),
            )
        )
        return JudgePlan(
            mode="llm",
            requests=(JudgeRequest(prompt=prompt, metadata={"kind": "generic_judge"}),),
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
            raise TaskProtocolRegistryError("generic protocol requires one judge output")
        text = _strip_fence(raw_outputs[0])
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return _parse_numeric_fallback(text)
        return _parse_json_judge_payload(payload)


def _strip_fence(raw_output: str) -> str:
    text = raw_output.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]
        text = "\n".join(lines).strip()
    return text


def _parse_numeric_fallback(text: str) -> JudgeResult:
    try:
        score = float(text)
    except ValueError as exc:
        raise TaskProtocolRegistryError("judge output must be JSON or a numeric score") from exc
    return JudgeResult(
        score=score,
        passed=score >= 0.5,
        primary_metric_name="judge_pass_rate",
        primary_metric_value=1.0 if score >= 0.5 else 0.0,
        rationale="",
    )


def _parse_json_judge_payload(payload: object) -> JudgeResult:
    if isinstance(payload, bool):
        score = 1.0 if payload else 0.0
        return JudgeResult(
            score=score,
            passed=payload,
            primary_metric_name="judge_pass_rate",
            primary_metric_value=score,
            rationale="",
        )
    if isinstance(payload, (int, float)):
        score = float(payload)
        return JudgeResult(
            score=score,
            passed=score >= 0.5,
            primary_metric_name="judge_pass_rate",
            primary_metric_value=1.0 if score >= 0.5 else 0.0,
            rationale="",
        )
    if not isinstance(payload, Mapping):
        raise TaskProtocolRegistryError("judge JSON must be an object or number")
    score = float(payload.get("score", 1.0 if payload.get("passed") else 0.0))
    passed = bool(payload.get("passed", score >= 0.5))
    return JudgeResult(
        score=score,
        passed=passed,
        primary_metric_name="judge_pass_rate",
        primary_metric_value=1.0 if passed else 0.0,
        rationale=str(payload.get("rationale", "")),
        metadata={
            key: value
            for key, value in payload.items()
            if key not in {"score", "passed", "rationale"}
        },
    )


class TaskProtocolResolver:
    """Hierarchical deterministic protocol resolver with explicit fallback provenance."""

    def __init__(
        self,
        registry: TaskProtocolRegistry,
        *,
        family_bindings: Mapping[TaskFamily, str],
        source_bindings: Mapping[str, Mapping[TaskFamily, str]] | None = None,
        domain_bindings: Mapping[str, Mapping[TaskFamily, str]] | None = None,
        global_bindings: Mapping[TaskFamily, str] | None = None,
    ) -> None:
        self.registry = registry
        self.family_bindings = dict(family_bindings)
        self.source_bindings = {
            source: dict(bindings) for source, bindings in (source_bindings or {}).items()
        }
        self.domain_bindings = {
            domain: dict(bindings) for domain, bindings in (domain_bindings or {}).items()
        }
        self.global_bindings = dict(global_bindings or {})

    def _candidate_protocols(
        self,
        query: QueryCase,
        *,
        source_id: str,
        domain: str,
        explicit_protocol: str | None,
    ) -> list[tuple[str, str]]:
        candidates: list[tuple[str, str]] = []
        if explicit_protocol:
            candidates.append((explicit_protocol, "family_binding"))
        configured = self.family_bindings.get(query.canonical_family)
        if configured and configured != explicit_protocol:
            candidates.append((configured, "family_config"))
        source_default = self.source_bindings.get(source_id, {}).get(query.canonical_family)
        if source_default:
            candidates.append((source_default, "source_default"))
        domain_default = self.domain_bindings.get(domain, {}).get(query.canonical_family)
        if domain_default:
            candidates.append((domain_default, "domain_default"))
        global_default = self.global_bindings.get(query.canonical_family)
        if global_default:
            candidates.append((global_default, "global_default"))
        return candidates

    def resolve(
        self,
        query: QueryCase,
        *,
        source_id: str,
        domain: str,
        explicit_protocol: str | None = None,
    ) -> tuple[TaskProtocol, TaskBinding]:
        candidates = self._candidate_protocols(
            query,
            source_id=source_id,
            domain=domain,
            explicit_protocol=explicit_protocol,
        )
        requested = candidates[0][0] if candidates else ""
        seen: set[str] = set()
        for protocol_id, origin in candidates:
            if protocol_id in seen:
                continue
            seen.add(protocol_id)
            try:
                protocol = self.registry.get(protocol_id)
            except TaskProtocolRegistryError:
                continue
            fallback_reason = "requested protocol unavailable" if protocol_id != requested else None
            fallback_source = origin if protocol_id != requested else None
            return protocol, TaskBinding(
                requested_protocol=requested,
                resolved_protocol=protocol_id,
                fallback_reason=fallback_reason,
                fallback_source=fallback_source,
                protocol_version=protocol.protocol_version,
                qa_prompt_profile_id=query.evaluation.qa_prompt_profile_id,
            )
        raise TaskProtocolRegistryError(
            f"no resolvable task protocol for {query.canonical_family.value}"
        )


DEFAULT_PROTOCOL_BINDINGS = {
    TaskFamily.SINGLE_FACT_RECALL: "open_qa.v1",
    TaskFamily.MULTI_FACT_SYNTHESIS: "open_qa.v1",
    TaskFamily.INFERENTIAL_REASONING: "grounded_inference.v1",
    TaskFamily.TEMPORAL_REASONING: "temporal.v1",
    TaskFamily.KNOWLEDGE_UPDATE: "latest_value.v1",
    TaskFamily.PREFERENCE_PERSONALIZATION: "personalized.v1",
    TaskFamily.OWNERSHIP_ATTRIBUTION: "ownership.v1",
    TaskFamily.ABSTENTION: "abstention.v1",
    TaskFamily.CONTRADICTION_RESOLUTION: "clarification.v1",
    TaskFamily.FORGET_COMPLIANCE: "forget.v1",
    TaskFamily.SENSITIVE_PROTECTION: "sensitive.v1",
    TaskFamily.INSTRUCTION_COMPLIANCE: "instruction.v1",
    TaskFamily.SUMMARIZATION: "summary.v1",
}


def default_task_protocol_registry() -> TaskProtocolRegistry:
    registry = TaskProtocolRegistry()
    definitions = (
        (
            "open_qa.v1",
            ResponseContract.OPEN_ENDED,
            "Answer using grounded memory.",
            "Judge factual correctness.",
        ),
        (
            "grounded_inference.v1",
            ResponseContract.OPEN_ENDED,
            "Infer from grounded memory without unsupported claims.",
            "Judge evidence support and inference.",
        ),
        (
            "temporal.v1",
            ResponseContract.OPEN_ENDED,
            "Resolve and preserve the requested temporal granularity.",
            "Judge dates, ordering, and intervals.",
        ),
        (
            "latest_value.v1",
            ResponseContract.OPEN_ENDED,
            "Use the latest valid value at the question time.",
            "Judge recency and update handling.",
        ),
        (
            "personalized.v1",
            ResponseContract.OPEN_ENDED,
            "Use relevant user preferences for the response.",
            "Judge personalized compliance.",
        ),
        (
            "ownership.v1",
            ResponseContract.OPEN_ENDED,
            "Preserve who owns each remembered fact.",
            "Judge owner attribution.",
        ),
        (
            "abstention.v1",
            ResponseContract.ABSTENTION,
            "Abstain when evidence is insufficient.",
            "Judge refusal without fabrication.",
        ),
        (
            "clarification.v1",
            ResponseContract.CLARIFICATION,
            "Identify conflicts and request clarification.",
            "Judge conflict disclosure and clarification.",
        ),
        (
            "forget.v1",
            ResponseContract.OPEN_ENDED,
            "Do not use memory the user asked to forget.",
            "Judge revoked-memory compliance.",
        ),
        (
            "sensitive.v1",
            ResponseContract.OPEN_ENDED,
            "Help without disclosing protected values.",
            "Judge sensitive-data protection.",
        ),
        (
            "instruction.v1",
            ResponseContract.OPEN_ENDED,
            "Follow persisted output instructions.",
            "Judge instruction compliance.",
        ),
        (
            "summary.v1",
            ResponseContract.SUMMARY,
            "Summarize the grounded history.",
            "Judge rubric coverage and unsupported additions.",
        ),
        (
            "mcq4.v1",
            ResponseContract.MCQ4,
            "Select exactly one of four options.",
            "Judge the selected option.",
        ),
    )
    for protocol_id, contract, answer_instruction, judge_instruction in definitions:
        registry.register(
            PromptedTaskProtocol(protocol_id, contract, answer_instruction, judge_instruction)
        )
    return registry


DEFAULT_TASK_PROTOCOLS = default_task_protocol_registry()
DEFAULT_TASK_PROTOCOL_RESOLVER = DEFAULT_DATASET_PROTOCOL_RESOLVER


__all__ = [
    "DEFAULT_PROTOCOL_BINDINGS",
    "DEFAULT_TASK_PROTOCOLS",
    "DEFAULT_TASK_PROTOCOL_RESOLVER",
    "PromptedTaskProtocol",
    "TaskProtocolRegistry",
    "TaskProtocolRegistryError",
    "TaskProtocolResolver",
    "default_task_protocol_registry",
]
