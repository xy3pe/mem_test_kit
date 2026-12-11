"""Unit tests for query-first selection, targeted selection, and SourceRegistry."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
import yaml

from mem_eval.benchmark.registry import (
    Capability,
    SourceRegistry,
    SourceRegistryError,
    SourceSelectionRequest,
    materialize_sampling_config,
    parse_sampling_config,
    select_source_bundle,
)
from mem_eval.benchmark.selection import SelectionCapacityError, select_query_first
from mem_eval.benchmark.sources.daily_v1_catalog import DailyV1CatalogSource
from mem_eval.common.contracts.benchmark import (
    BenchmarkBundle,
    ContextProfile,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    SelectedBenchmarkBundle,
    TaskFamily,
)
from mem_eval.common.contracts.qa_prompt_profiles import (
    AML_COMPETITION_PROFILE_ID,
    DAILY_NATIVE_PROFILE_ID,
)
from mem_eval.common.contracts.serialization import canonical_sha256

_PROFILE = ContextProfile("full", "full", None)
_CONFIGS_DIR = Path("configs/sampling")


def _make_history(history_id: str) -> HistoryCase:
    return HistoryCase(
        history_id=history_id,
        dataset_id="fixture",
        source_version="v1",
        context_profile_id="full",
        scope_org="fixture",
        scope_user=history_id,
        events=(
            HistoryEvent(
                event_id=f"{history_id}:e1",
                turn_id="1",
                session_id="s1",
                role="user",
                content="fixture",
            ),
        ),
    )


def _make_query(query_id: str, history_id: str, family: TaskFamily) -> QueryCase:
    return QueryCase(
        query_id=query_id,
        history_id=history_id,
        question=query_id,
        canonical_family=family,
        raw_family=family.value,
    )


def _fixture_data() -> tuple[tuple[HistoryCase, ...], tuple[QueryCase, ...]]:
    histories = (_make_history("h1"), _make_history("h2"))
    queries = (
        _make_query("a1", "h1", TaskFamily.SINGLE_FACT_RECALL),
        _make_query("t1", "h1", TaskFamily.TEMPORAL_REASONING),
        _make_query("a3", "h2", TaskFamily.SINGLE_FACT_RECALL),
        _make_query("t2", "h2", TaskFamily.TEMPORAL_REASONING),
        _make_query("t3", "h2", TaskFamily.TEMPORAL_REASONING),
    )
    return histories, queries


class _BundleSource:
    def __init__(self, bundle: BenchmarkBundle) -> None:
        self._bundle = bundle
        self.source_id = bundle.source_id
        self.source_version = bundle.source_version

    def capabilities(self) -> Capability:
        return Capability(
            self.source_id,
            frozenset({TaskFamily.SINGLE_FACT_RECALL, TaskFamily.TEMPORAL_REASONING}),
            frozenset({"text"}),
            frozenset({"open_qa.v1"}),
            {"full": _PROFILE},
        )

    @staticmethod
    def default_task_bindings() -> dict[TaskFamily, str]:
        return {TaskFamily.SINGLE_FACT_RECALL: "open_qa.v1"}

    def materialize(self, request: SourceSelectionRequest) -> SelectedBenchmarkBundle:
        return select_source_bundle(self._bundle, request)


def test_history_affinity_and_determinism() -> None:
    histories, queries = _fixture_data()
    first = select_query_first(
        histories,
        queries,
        {"single_fact_recall": 1, "temporal_reasoning": 2},
        source_id="fixture",
        source_version="v1",
        mapping_version="map-v1",
        context_profile=_PROFILE,
        selection_key="campaign-1",
    )
    second = select_query_first(
        histories,
        queries,
        {"single_fact_recall": 1, "temporal_reasoning": 2},
        source_id="fixture",
        source_version="v1",
        mapping_version="map-v1",
        context_profile=_PROFILE,
        selection_key="campaign-1",
    )
    assert {item.history_id for item in first.histories} == {"h2"}
    assert {item.query_id for item in first.queries} == {"a3", "t2", "t3"}
    assert first.diagnostics.history_reuse_count == 1
    assert canonical_sha256(first) == canonical_sha256(second)


def test_subset_cannot_draw_outside_reference_pool() -> None:
    histories, queries = _fixture_data()
    raw = BenchmarkBundle("fixture", "v1", "map-v1", _PROFILE, histories, queries)
    pool = {
        "selection_key": "campaign-1",
        "family_query_quotas": {"single_fact_recall": 1, "temporal_reasoning": 2},
    }
    req = SourceSelectionRequest(
        "full", {"single_fact_recall": 1}, "subset", {"selection_pool": pool}
    )
    assert [q.query_id for q in select_source_bundle(raw, req).queries] == ["a3"]

    too_many = SourceSelectionRequest(
        "full", {"single_fact_recall": 2}, "subset", {"selection_pool": pool}
    )
    with pytest.raises(SelectionCapacityError):
        select_source_bundle(raw, too_many)


def test_family_quota_is_balanced_across_selected_histories() -> None:
    histories = (_make_history("h1"), _make_history("h2"))
    queries = tuple(
        _make_query(f"h1:{index}", "h1", TaskFamily.SINGLE_FACT_RECALL) for index in range(19)
    ) + tuple(
        _make_query(f"h2:{index}", "h2", TaskFamily.SINGLE_FACT_RECALL) for index in range(15)
    )
    bundle = select_query_first(
        histories,
        queries,
        {"single_fact_recall": 20},
        source_id="fixture",
        source_version="v1",
        mapping_version="map-v1",
        context_profile=_PROFILE,
        selection_key="campaign-1",
    )
    assert Counter(item.history_id for item in bundle.queries) == Counter({"h1": 10, "h2": 10})
    assert bundle.diagnostics.selected_history_count_by_family == {"single_fact_recall": 2}
    assert bundle.sampling_algorithm_version == "query-first-balanced-v2"


def test_capacity_failure_is_explicit() -> None:
    histories, queries = _fixture_data()
    with pytest.raises(SelectionCapacityError):
        select_query_first(
            histories,
            queries,
            {"single_fact_recall": 3},
            source_id="fixture",
            source_version="v1",
            mapping_version="map-v1",
            context_profile=_PROFILE,
            selection_key="campaign-1",
        )


def test_targeted_selection_materializes_and_fails_on_missing() -> None:
    histories, queries = _fixture_data()
    raw_primary = BenchmarkBundle("fixture", "v1", "map-v1", _PROFILE, histories, queries)
    raw_other = BenchmarkBundle(
        "other",
        "v1",
        "map-v1",
        _PROFILE,
        (_make_history("h_other"),),
        (_make_query("other_q1", "h_other", TaskFamily.SINGLE_FACT_RECALL),),
    )
    registry = SourceRegistry()
    registry.register("fixture", lambda: _BundleSource(raw_primary))
    registry.register("other", lambda: _BundleSource(raw_other))

    cfg = {
        "sampling": {
            "selection_key": "targeted-deadbeef12345678",
            "selection_kind": "targeted",
            "is_smoke": True,
            "targeted_query_ids": ["a1"],
            "sources": {
                "fixture": {
                    "context_profile_id": "full",
                    "family_query_quotas": {"single_fact_recall": 1, "temporal_reasoning": 2},
                },
                "other": {
                    "context_profile_id": "full",
                    "family_query_quotas": {"single_fact_recall": 1},
                },
            },
        }
    }
    selections = materialize_sampling_config(cfg, registry)
    assert list(selections) == ["fixture"]
    assert [q.query_id for q in selections["fixture"].queries] == ["a1"]
    assert [h.history_id for h in selections["fixture"].histories] == ["h1"]

    missing_cfg = {"sampling": {**cfg["sampling"], "targeted_query_ids": ["a1", "does_not_exist"]}}
    with pytest.raises(SourceRegistryError, match="does_not_exist"):
        materialize_sampling_config(missing_cfg, registry)


def test_registry_duplicate_and_unknown_failures() -> None:
    histories, queries = _fixture_data()
    raw = BenchmarkBundle("fake", "v1", "map-v1", _PROFILE, histories, queries)
    registry = SourceRegistry()
    registry.register("fake", lambda: _BundleSource(raw))
    assert registry.create("fake").capabilities().domain == "fake"
    assert registry.ids() == ("fake",)
    with pytest.raises(SourceRegistryError):
        registry.register("fake", lambda: _BundleSource(raw))
    with pytest.raises(SourceRegistryError):
        registry.create("unknown")


def test_parse_sampling_config_and_repo_templates() -> None:
    requests = parse_sampling_config(
        {
            "sources": {
                "personamem": {
                    "context_profile_id": "32k",
                    "family_query_quotas": {"sensitive_protection": 2},
                    "options": {"profile_policy": "dialogue_only"},
                }
            }
        },
        selection_key="campaign-1",
    )
    assert requests["personamem"].context_profile_id == "32k"
    assert requests["personamem"].options["profile_policy"] == "dialogue_only"

    daily_raw = (_CONFIGS_DIR / "multi_dataset_sampling.daily.yml").read_text(encoding="utf-8")
    daily_reqs = parse_sampling_config(yaml.safe_load(daily_raw))
    totals: Counter[str] = Counter()
    for req in daily_reqs.values():
        totals.update(req.family_query_quotas)
    assert dict(totals) == {family.value: 30 for family in TaskFamily}
    assert sum(totals.values()) == 390
    assert daily_reqs["beam"].selection_key == "daily-v1:beam"
    assert daily_reqs["personamem"].options["qa_prompt_profile"] == DAILY_NATIVE_PROFILE_ID

    with pytest.raises(SourceRegistryError):
        parse_sampling_config(yaml.safe_load(daily_raw), selection_key="different-selection")

    aml_cfg = yaml.safe_load(
        (_CONFIGS_DIR / "multi_dataset_sampling.aml-competition.yml").read_text(encoding="utf-8")
    )
    aml_reqs = parse_sampling_config(aml_cfg)
    assert all(
        req.options["qa_prompt_profile"] == AML_COMPETITION_PROFILE_ID for req in aml_reqs.values()
    )

    cfg_422 = yaml.safe_load(
        (_CONFIGS_DIR / "multi_dataset_sampling.daily-422.yml").read_text(encoding="utf-8")
    )
    assert (
        sum(sum(r.family_query_quotas.values()) for r in parse_sampling_config(cfg_422).values())
        == 422
    )

    cfg_444 = yaml.safe_load(
        (_CONFIGS_DIR / "multi_dataset_sampling.daily-444.yml").read_text(encoding="utf-8")
    )
    assert (
        sum(sum(r.family_query_quotas.values()) for r in parse_sampling_config(cfg_444).values())
        == 444
    )


@pytest.mark.parametrize(("previous", "expanded"), [(422, 862), (444, 884)])
def test_daily_locomo_expansion_preserves_selection_keys(previous: int, expanded: int) -> None:
    def read_preset(size: int) -> dict[str, SourceSelectionRequest]:
        path = _CONFIGS_DIR / f"multi_dataset_sampling.daily-{size}.yml"
        return parse_sampling_config(yaml.safe_load(path.read_text(encoding="utf-8")))

    before, after = read_preset(previous), read_preset(expanded)
    assert before.keys() == after.keys()
    assert sum(sum(req.family_query_quotas.values()) for req in after.values()) == expanded
    for source_id, request in after.items():
        if source_id == "locomo_refined":
            assert request.selection_key == "daily-v1-422:locomo_refined"
            assert sum(request.family_query_quotas.values()) == 500
        else:
            assert request.family_query_quotas == before[source_id].family_query_quotas
            if source_id in {"personamem", "beam", "longmemeval"}:
                assert request.selection_key == before[source_id].selection_key


def test_perltqa_daily_presets_retain_curated_questions() -> None:
    source_id = "perltqa_zh"
    catalog = Path("datasets/daily-v1")
    source = DailyV1CatalogSource(source_id=source_id, catalog_root=catalog)
    manifest = json.loads((catalog / "daily-v1-manifest.json").read_text(encoding="utf-8"))
    original = {
        key.partition(":")[2]
        for key in manifest["selection"]["sampling_config"]["added_query_keys"]
        if key.startswith(f"{source_id}:")
    }
    assert len(original) == 10
    current_sets = []
    for size in (422, 444, 862, 884, 1152, 1174):
        path = _CONFIGS_DIR / f"multi_dataset_sampling.daily-{size}.yml"
        requests = parse_sampling_config(yaml.safe_load(path.read_text(encoding="utf-8")))
        assert sum(sum(req.family_query_quotas.values()) for req in requests.values()) == size
        selected = source.materialize(requests[source_id])
        query_ids = {q.query_id for q in selected.queries}
        if size in (1152, 1174):
            assert original < query_ids and len(query_ids) == 300
            assert sorted(Counter(q.history_id for q in selected.queries).values()) == [150, 150]
            current_sets.append(query_ids)
        else:
            assert query_ids == original
    assert current_sets[0] == current_sets[1]


def test_targeted_sampling_config_validation() -> None:
    sources = {
        "personamem": {
            "context_profile_id": "32k",
            "family_query_quotas": {"sensitive_protection": 2},
            "options": {"profile_policy": "official_system_profile"},
        }
    }
    requests = parse_sampling_config(
        {
            "sampling": {
                "selection_key": "targeted-1234567890abcdef",
                "selection_kind": "targeted",
                "is_smoke": True,
                "targeted_query_ids": ["persona:66:query:6", "persona:66:query:6"],
                "sources": sources,
            }
        }
    )
    assert requests["personamem"].options["targeted_query_ids"] == ("persona:66:query:6",)

    for bad_cfg in (
        {"sampling": {"selection_key": "t", "selection_kind": "targeted", "sources": sources}},
        {"sampling": {"selection_key": "t", "is_smoke": "yes", "sources": sources}},
        {"sampling": {"selection_key": "t", "unknown_extra": 1, "sources": sources}},
    ):
        with pytest.raises(SourceRegistryError):
            parse_sampling_config(bad_cfg)
