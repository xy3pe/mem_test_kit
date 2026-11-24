import unittest
from collections import Counter
from pathlib import Path

import yaml

from template.evaluation.benchmark.source import (
    SourceRegistry,
    SourceRegistryError,
    parse_sampling_config,
)
from template.evaluation.contracts.benchmark import ContextProfile, TaskFamily
from template.evaluation.benchmark.source import Capability


class FakeSource:
    source_id = "fake"
    source_version = "v1"

    def capabilities(self):
        return Capability(
            "text",
            frozenset({TaskFamily.SINGLE_FACT_RECALL}),
            frozenset({"text"}),
            frozenset({"open_qa.v1"}),
            {"full": ContextProfile("full", "full", None)},
        )

    def default_task_bindings(self):
        return {TaskFamily.SINGLE_FACT_RECALL: "open_qa.v1"}

    def materialize(self, request):
        return None


class SourceRegistryTests(unittest.TestCase):
    def test_registry_is_explicit_and_duplicate_ids_fail(self):
        registry = SourceRegistry()
        registry.register("fake", FakeSource)
        source = registry.create("fake")
        self.assertEqual(source.capabilities().domain, "text")
        with self.assertRaises(SourceRegistryError):
            registry.register("fake", FakeSource)
        with self.assertRaises(SourceRegistryError):
            registry.create("unknown")

    def test_nested_sampling_config_binds_profile_and_quotas(self):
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
        request = requests["personamem"]
        self.assertEqual(request.context_profile_id, "32k")
        self.assertEqual(request.family_query_quotas, {"sensitive_protection": 2})
        self.assertEqual(request.options["profile_policy"], "dialogue_only")

    def test_daily_sampling_config_has_exact_family_coverage(self):
        path = Path("template/evaluation/configs/multi_dataset_sampling.daily.yml")
        raw = path.read_text(encoding="utf-8")
        requests = parse_sampling_config(
            yaml.safe_load(raw),
        )
        expected = {
            "locomo_refined": {
                "single_fact_recall": 10,
                "multi_fact_synthesis": 10,
                "temporal_reasoning": 10,
                "inferential_reasoning": 30,
            },
            "longmemeval": {
                "single_fact_recall": 10,
                "multi_fact_synthesis": 10,
                "temporal_reasoning": 10,
                "knowledge_update": 15,
                "preference_personalization": 10,
                "abstention": 15,
            },
            "personamem": {
                "preference_personalization": 10,
                "forget_compliance": 30,
                "sensitive_protection": 30,
                "ownership_attribution": 30,
            },
            "beam": {
                "single_fact_recall": 10,
                "multi_fact_synthesis": 10,
                "temporal_reasoning": 10,
                "knowledge_update": 15,
                "preference_personalization": 10,
                "abstention": 15,
                "contradiction_resolution": 30,
                "instruction_compliance": 30,
                "summarization": 30,
            },
        }
        self.assertEqual(
            {source_id: request.family_query_quotas for source_id, request in requests.items()},
            expected,
        )
        self.assertEqual(
            {source_id: request.context_profile_id for source_id, request in requests.items()},
            {
                "locomo_refined": "full",
                "longmemeval": "longmemeval_s",
                "personamem": "32k",
                "beam": "100k",
            },
        )
        totals = Counter()
        for quotas in expected.values():
            totals.update(quotas)
        self.assertEqual(dict(totals), {family.value: 30 for family in TaskFamily})
        self.assertEqual(
            {source_id: sum(quotas.values()) for source_id, quotas in expected.items()},
            {
                "locomo_refined": 60,
                "longmemeval": 70,
                "personamem": 100,
                "beam": 160,
            },
        )
        self.assertEqual(sum(totals.values()), 390)
        self.assertEqual(requests["beam"].selection_key, "daily-v1:beam")
        with self.assertRaises(SourceRegistryError):
            parse_sampling_config(
                yaml.safe_load(raw),
                selection_key="different-selection",
            )
        self.assertEqual(
            requests["personamem"].options,
            {
                "evaluation_profile": "personamem-v2-official-mcq",
                "profile_policy": "official_system_profile",
            },
        )
        self.assertIn("longmemeval_s_cleaned.json", raw)

    def test_repository_sampling_template_parses(self):
        path = Path("template/evaluation/configs/multi_dataset_sampling.example.yml")
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        requests = parse_sampling_config(config, selection_key="campaign-1")
        self.assertEqual(
            set(requests),
            {"locomo_refined", "longmemeval", "personamem", "beam"},
        )
        self.assertEqual(requests["personamem"].context_profile_id, "32k")


if __name__ == "__main__":
    unittest.main()
