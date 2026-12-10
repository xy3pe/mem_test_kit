"""Canonical DatasetSource adapter for pre-materialized datasets/daily-v1 catalog sources."""

from __future__ import annotations

import csv
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mem_eval.benchmark.registry import (
    Capability,
    SourceRegistryError,
    SourceSelectionRequest,
    select_source_bundle,
)
from mem_eval.common.contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    TaskFamily,
)

CATALOG_EXTENDED_SOURCES = frozenset(
    {
        "groupmembench",
        "halumem",
        "lifebench_zh",
        "perltqa_zh",
        "timlmembench_zh",
    }
)

_SOURCE_CONTEXT_PROFILES: dict[str, ContextProfile] = {
    "groupmembench": ContextProfile(
        profile_id="domain",
        source_variant="groupmembench-domain",
        token_budget=None,
        description="GroupMemBench full domain multi-party group chat history",
    ),
    "halumem": ContextProfile(
        profile_id="medium_prefix",
        source_variant="halumem-medium-prefix",
        token_budget=None,
        description="HaluMem Medium session-prefix dialogue history",
    ),
    "lifebench_zh": ContextProfile(
        profile_id="full_year",
        source_variant="lifebench-zh-full-year",
        token_budget=None,
        description="LifeBench 2.0 Chinese full-year multi-source life logs",
    ),
    "perltqa_zh": ContextProfile(
        profile_id="full_persona",
        source_variant="perltqa-zh-full-persona",
        token_budget=None,
        description="PerLTQA Chinese persona profile, relationships, events, and dialogues",
    ),
    "timlmembench_zh": ContextProfile(
        profile_id="session_prefix",
        source_variant="timlmembench-zh-session-prefix",
        token_budget=None,
        description="TimlMemBench Chinese session-prefix governance dialogue history",
    ),
}

_SOURCE_PROTOCOLS: dict[str, tuple[str, str]] = {
    "groupmembench": ("groupmembench-semantic-qa-v1", "groupmembench-qa-v1"),
    "halumem": ("halumem-qa-three-way-v1", "halumem-qa-v1"),
    "lifebench_zh": ("lifebench-zh-score-points-v2", "daily-zh-grounded-qa-v1"),
    "perltqa_zh": ("perltqa-zh-reference-answer-v1", "daily-zh-grounded-qa-v1"),
    "timlmembench_zh": ("timlmembench-zh-answer-policy-v1", "daily-zh-grounded-qa-v1"),
}

MAPPING_VERSION = "daily-v1-catalog-v1"


def _unique_non_empty(values: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    seen: list[str] = []
    seen_set: set[str] = set()
    for item in values:
        text = str(item)
        if text.strip() and text not in seen_set:
            seen_set.add(text)
            seen.append(text)
    return tuple(seen)


class DailyV1CatalogSource:
    """DatasetSource loading one source_id directly from datasets/daily-v1/."""

    def __init__(
        self,
        *,
        source_id: str,
        catalog_root: str | Path,
        source_version: str = "",
    ) -> None:
        if source_id not in CATALOG_EXTENDED_SOURCES:
            raise SourceRegistryError(f"unsupported daily-v1 catalog source: {source_id!r}")
        self.source_id = source_id
        self.catalog_root = Path(catalog_root).resolve()
        if not self.catalog_root.is_dir():
            raise SourceRegistryError(
                f"daily-v1 catalog directory does not exist: {self.catalog_root}"
            )
        self.source_version = source_version or f"{source_id}-daily-v1"
        self._context_profile = _SOURCE_CONTEXT_PROFILES[source_id]
        self._eval_profile_id, self._qa_prompt_profile_id = _SOURCE_PROTOCOLS[source_id]

    def capabilities(self) -> Capability:
        return Capability(
            domain=self.source_id,
            families=frozenset(TaskFamily),
            required_inputs=frozenset({"daily_v1_catalog_root"}),
            protocols=frozenset({self._eval_profile_id}),
            context_profiles={self._context_profile.profile_id: self._context_profile},
        )

    def default_task_bindings(self) -> Mapping[TaskFamily, str]:
        return {family: self._eval_profile_id for family in TaskFamily}

    def _load_queries(
        self,
        queries_csv: Path,
        details_jsonl: Path,
        evaluation_profile: str,
        qa_prompt_profile: str,
    ) -> tuple[list[QueryCase], set[str]]:
        target_query_keys: list[str] = []
        with queries_csv.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                if row.get("source_id") == self.source_id:
                    target_query_keys.append(row["query_key"])
        target_key_set = set(target_query_keys)

        details_by_key: dict[str, dict[str, Any]] = {}
        with details_jsonl.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                obj = json.loads(line)
                qkey = obj.get("query_key")
                if qkey in target_key_set:
                    details_by_key[qkey] = obj["query"]

        queries: list[QueryCase] = []
        referenced_histories: set[str] = set()
        for qkey in target_query_keys:
            qdoc = details_by_key.get(qkey)
            if not isinstance(qdoc, dict):
                raise SourceRegistryError(f"daily-v1 query detail missing for {qkey!r}")
            ev_doc = qdoc.get("evaluation") or {}
            eval_spec = EvaluationSpec(
                profile_id=str(ev_doc.get("profile_id") or evaluation_profile),
                qa_prompt_profile_id=str(ev_doc.get("qa_prompt_profile_id") or qa_prompt_profile),
                reference_answers=_unique_non_empty(ev_doc.get("reference_answers")),
                rubric_items=_unique_non_empty(ev_doc.get("rubric_items")),
                answer_options=_unique_non_empty(ev_doc.get("answer_options")),
                metadata=dict(ev_doc.get("metadata") or {}),
            )
            hid = str(qdoc["history_id"])
            referenced_histories.add(hid)
            q_meta = dict(qdoc.get("metadata") or {})
            q_meta.setdefault("source_id", self.source_id)
            queries.append(
                QueryCase(
                    query_id=str(qdoc["query_id"]),
                    history_id=hid,
                    question=str(qdoc["question"]),
                    canonical_family=TaskFamily(str(qdoc["canonical_family"])),
                    raw_family=str(qdoc.get("raw_family") or qdoc["canonical_family"]),
                    response_contract=ResponseContract(
                        str(qdoc.get("response_contract") or "open_ended")
                    ),
                    question_time=qdoc.get("question_time"),
                    evaluation=eval_spec,
                    evidence_event_ids=_unique_non_empty(qdoc.get("evidence_event_ids")),
                    answer_session_ids=_unique_non_empty(qdoc.get("answer_session_ids")),
                    tags=dict(qdoc.get("tags") or {}),
                    metadata=q_meta,
                )
            )
        return queries, referenced_histories

    def _load_histories(
        self, histories_csv: Path, referenced_histories: set[str]
    ) -> list[HistoryCase]:
        histories: list[HistoryCase] = []
        with histories_csv.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                if row.get("source_id") != self.source_id:
                    continue
                hid = row["history_id"]
                if hid not in referenced_histories:
                    continue
                hpath = (self.catalog_root / row["history_artifact_path"]).resolve()
                if not hpath.is_file():
                    raise SourceRegistryError(f"daily-v1 history artifact missing: {hpath}")
                hdoc = json.loads(hpath.read_text(encoding="utf-8"))
                events: list[HistoryEvent] = []
                for idx, ev in enumerate(hdoc.get("events") or []):
                    content = str(ev.get("content") or "")
                    if not content.strip():
                        content = "(empty)"
                    events.append(
                        HistoryEvent(
                            event_id=str(ev.get("event_id") or f"{hid}:e{idx}"),
                            turn_id=str(ev.get("turn_id") or f"{idx}"),
                            session_id=str(ev.get("session_id") or "s0"),
                            role=str(ev.get("role") or "user"),
                            content=content,
                            timestamp=ev.get("timestamp"),
                            metadata=dict(ev.get("metadata") or {}),
                        )
                    )
                histories.append(
                    HistoryCase(
                        history_id=hid,
                        dataset_id=str(hdoc.get("dataset_id") or self.source_id),
                        source_version=str(hdoc.get("source_version") or self.source_version),
                        context_profile_id=self._context_profile.profile_id,
                        scope_org=self.source_id,
                        scope_user=hid,
                        events=tuple(events),
                        metadata=dict(hdoc.get("history_metadata") or {}),
                    )
                )
        return histories

    def _load_bundle(self, *, evaluation_profile: str, qa_prompt_profile: str) -> BenchmarkBundle:
        if evaluation_profile != self._eval_profile_id:
            raise SourceRegistryError(
                f"{self.source_id} requires evaluation_profile={self._eval_profile_id!r}, "
                f"got {evaluation_profile!r}"
            )
        if qa_prompt_profile != self._qa_prompt_profile_id:
            raise SourceRegistryError(
                f"{self.source_id} requires qa_prompt_profile={self._qa_prompt_profile_id!r}, "
                f"got {qa_prompt_profile!r}"
            )
        histories_csv = self.catalog_root / "daily-v1-histories.csv"
        queries_csv = self.catalog_root / "daily-v1-queries.csv"
        details_jsonl = self.catalog_root / "daily-v1-query-details.jsonl"
        for req_path in (histories_csv, queries_csv, details_jsonl):
            if not req_path.is_file():
                raise SourceRegistryError(f"daily-v1 catalog file missing: {req_path}")

        queries, referenced_histories = self._load_queries(
            queries_csv, details_jsonl, evaluation_profile, qa_prompt_profile
        )
        histories = self._load_histories(histories_csv, referenced_histories)
        if not histories or not queries:
            raise SourceRegistryError(
                f"daily-v1 catalog produced empty bundle for {self.source_id!r}"
            )
        return BenchmarkBundle(
            source_id=self.source_id,
            source_version=self.source_version,
            mapping_version=MAPPING_VERSION,
            context_profile=self._context_profile,
            histories=tuple(histories),
            queries=tuple(queries),
        )

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        evaluation_profile = str(request.options.get("evaluation_profile") or self._eval_profile_id)
        qa_prompt_profile = str(
            request.options.get("qa_prompt_profile") or self._qa_prompt_profile_id
        )
        bundle = self._load_bundle(
            evaluation_profile=evaluation_profile,
            qa_prompt_profile=qa_prompt_profile,
        )
        return select_source_bundle(bundle, request)


__all__ = [
    "CATALOG_EXTENDED_SOURCES",
    "MAPPING_VERSION",
    "DailyV1CatalogSource",
]
