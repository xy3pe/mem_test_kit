"""Unit tests for the 5 extended daily-v1 catalog sources, protocols, and 422/444 sampling YAMLs."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import yaml

from template.evaluation.benchmark.daily_v1_catalog_source import (
    CATALOG_EXTENDED_SOURCES,
    DailyV1CatalogSource,
)
from template.evaluation.benchmark.source import parse_sampling_config
from template.evaluation.model_access.dataset_protocols.registry import (
    DEFAULT_DATASET_PROTOCOL_RESOLVER,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
CATALOG_ROOT = REPO_ROOT / "datasets" / "daily-v1"
CONFIGS_DIR = REPO_ROOT / "template" / "evaluation" / "configs"


class DailyV1ExtendedTests(unittest.TestCase):
    def test_sampling_422_and_444_yaml_totals_and_catalog_materialization(self) -> None:
        cfg_422 = yaml.safe_load(
            (CONFIGS_DIR / "multi_dataset_sampling.daily-422.yml").read_text(
                encoding="utf-8"
            )
        )
        reqs_422 = parse_sampling_config(cfg_422)
        self.assertEqual(
            sum(sum(r.family_query_quotas.values()) for r in reqs_422.values()),
            422,
        )
        self.assertEqual(
            set(reqs_422),
            {
                "locomo_refined",
                "longmemeval",
                "personamem",
                "beam",
                "halumem",
                "perltqa_zh",
                "timlmembench_zh",
            },
        )

        cfg_444 = yaml.safe_load(
            (CONFIGS_DIR / "multi_dataset_sampling.daily-444.yml").read_text(
                encoding="utf-8"
            )
        )
        reqs_444 = parse_sampling_config(cfg_444)
        self.assertEqual(
            sum(sum(r.family_query_quotas.values()) for r in reqs_444.values()),
            444,
        )
        self.assertEqual(
            set(reqs_444) & CATALOG_EXTENDED_SOURCES,
            CATALOG_EXTENDED_SOURCES,
        )

        # Materialize the compact extended sources (halumem, perltqa_zh, timlmembench_zh) from real catalog
        expected_counts = {
            "halumem": (4, 12),
            "perltqa_zh": (2, 10),
            "timlmembench_zh": (8, 10),
        }
        for src, (exp_h, exp_q) in expected_counts.items():
            bundle = DailyV1CatalogSource(
                source_id=src, catalog_root=CATALOG_ROOT
            ).materialize(reqs_444[src])
            self.assertEqual(len(bundle.histories), exp_h, src)
            self.assertEqual(len(bundle.queries), exp_q, src)
            for query in bundle.queries:
                protocol, binding = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
                    query, source_id=src
                )
                self.assertEqual(binding.resolved_protocol, protocol.protocol_id)

    def test_all_five_extended_protocols_answer_judge_and_score(self) -> None:
        cfg_444 = yaml.safe_load(
            (CONFIGS_DIR / "multi_dataset_sampling.daily-444.yml").read_text(
                encoding="utf-8"
            )
        )
        reqs = parse_sampling_config(cfg_444)

        # 1. perltqa_zh
        p_bundle = DailyV1CatalogSource(
            source_id="perltqa_zh", catalog_root=CATALOG_ROOT
        ).materialize(reqs["perltqa_zh"])
        pq = p_bundle.queries[0]
        p_proto, _ = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
            pq, source_id="perltqa_zh"
        )
        p_in = p_proto.build_answer_input(pq, ["张小红的同事是刘明。"])
        self.assertIn("张小红", p_in.prompt.messages[0].content)
        p_ans = p_proto.parse_answer("答案：刘明")
        self.assertEqual(p_ans.answer, "刘明")
        p_plan = p_proto.build_judge_plan(pq, p_ans)
        self.assertEqual(p_plan.mode, "llm")
        p_res = p_proto.parse_judge_results(
            pq, p_ans, p_plan, (json.dumps({"reasoning": "一致", "label": "CORRECT"}),)
        )
        self.assertTrue(p_res.passed)
        self.assertEqual(p_res.primary_metric_name, "perltqa_zh_accuracy")

        # 2. timlmembench_zh
        t_bundle = DailyV1CatalogSource(
            source_id="timlmembench_zh", catalog_root=CATALOG_ROOT
        ).materialize(reqs["timlmembench_zh"])
        tq = t_bundle.queries[0]
        t_proto, _ = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
            tq, source_id="timlmembench_zh"
        )
        t_ans = t_proto.parse_answer("不能外传该视频，应按要求删除。")
        t_plan = t_proto.build_judge_plan(tq, t_ans)
        self.assertIn("answer_policy", t_plan.requests[0].prompt.messages[1].content)
        t_res = t_proto.parse_judge_results(
            tq, t_ans, t_plan, (json.dumps({"reasoning": "符合边界", "label": "CORRECT"}),)
        )
        self.assertTrue(t_res.passed)
        self.assertEqual(t_res.primary_metric_name, "timlmembench_zh_accuracy")

        # 3. halumem (Correct / Hallucination / Omission)
        h_bundle = DailyV1CatalogSource(
            source_id="halumem", catalog_root=CATALOG_ROOT
        ).materialize(reqs["halumem"])
        hq = h_bundle.queries[0]
        h_proto, _ = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
            hq, source_id="halumem"
        )
        h_ans = h_proto.parse_answer("Over 5,000 guests.")
        h_plan = h_proto.build_judge_plan(hq, h_ans)
        h_ok = h_proto.parse_judge_results(
            hq, h_ans, h_plan, (json.dumps({"reasoning": "Matches", "verdict": "Correct"}),)
        )
        self.assertEqual(h_ok.score, 1.0)
        self.assertEqual(h_ok.metadata["halumem_hallucination"], 0.0)
        h_hall = h_proto.parse_judge_results(
            hq, h_ans, h_plan, (json.dumps({"reasoning": "Invented", "verdict": "Hallucination"}),)
        )
        self.assertEqual(h_hall.score, 0.0)
        self.assertFalse(h_hall.passed)
        self.assertEqual(h_hall.metadata["halumem_hallucination"], 1.0)

        # 4. lifebench_zh (weighted score_points)
        l_bundle = DailyV1CatalogSource(
            source_id="lifebench_zh", catalog_root=CATALOG_ROOT
        ).materialize(reqs["lifebench_zh"])
        lq = l_bundle.queries[0]
        l_proto, _ = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
            lq, source_id="lifebench_zh"
        )
        n_pts = len(lq.evaluation.metadata.get("score_points") or [])
        self.assertGreater(n_pts, 0)
        l_ans = l_proto.parse_answer("第一件事是报名课程。")
        l_plan = l_proto.build_judge_plan(lq, l_ans)
        l_res = l_proto.parse_judge_results(
            lq,
            l_ans,
            l_plan,
            (json.dumps({"reasoning": "partial", "hits": [True] + [False] * (n_pts - 1)}),),
        )
        self.assertGreater(l_res.score, 0.0)
        self.assertLess(l_res.score, 1.0)
        self.assertEqual(l_res.primary_metric_name, "lifebench_zh_score_points_ratio")

        # 5. groupmembench (protocol check using query detail without loading 60k events)
        g_query = None
        for line in (CATALOG_ROOT / "daily-v1-query-details.jsonl").read_text(encoding="utf-8").splitlines():
            if line.startswith('{"query":') or '"groupmembench:' in line:
                obj = json.loads(line)
                if obj["query_key"].startswith("groupmembench:"):
                    g_query = obj["query"]
                    break
        self.assertIsNotNone(g_query)
        from template.evaluation.contracts.benchmark import (
            EvaluationSpec,
            QueryCase,
            ResponseContract,
            TaskFamily,
        )

        gq = QueryCase(
            query_id=g_query["query_id"],
            history_id=g_query["history_id"],
            question=g_query["question"],
            canonical_family=TaskFamily(g_query["canonical_family"]),
            raw_family=g_query["raw_family"],
            response_contract=ResponseContract(g_query["response_contract"]),
            evaluation=EvaluationSpec(
                profile_id=g_query["evaluation"]["profile_id"],
                qa_prompt_profile_id=g_query["evaluation"]["qa_prompt_profile_id"],
                reference_answers=tuple(g_query["evaluation"]["reference_answers"]),
                metadata=g_query["evaluation"]["metadata"],
            ),
        )
        g_proto, _ = DEFAULT_DATASET_PROTOCOL_RESOLVER.resolve(
            gq, source_id="groupmembench"
        )
        g_ans = g_proto.parse_answer("owner, backup owner, timezone, refresh SLA")
        g_plan = g_proto.build_judge_plan(gq, g_ans)
        g_ok = g_proto.parse_judge_results(
            gq, g_ans, g_plan, (json.dumps({"reasoning": "Exact", "verdict": "Correct"}),)
        )
        self.assertTrue(g_ok.passed)
        g_unclear = g_proto.parse_judge_results(
            gq, g_ans, g_plan, ("not valid json at all",)
        )
        self.assertFalse(g_unclear.passed)
        self.assertEqual(g_unclear.metadata["verdict"], "Unclear")


if __name__ == "__main__":
    unittest.main()
