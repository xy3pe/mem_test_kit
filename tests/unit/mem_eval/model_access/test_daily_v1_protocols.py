"""Unit tests for the 5 extended daily-v1 dataset protocols (EN and ZH)."""

from __future__ import annotations

import unittest

from mem_eval.common.contracts.benchmark import (
    EvaluationSpec,
    QueryCase,
    ResponseContract,
    TaskFamily,
)
from mem_eval.model_access.dataset_protocols.daily_v1_en import (
    GROUPMEMBENCH_EVAL_PROFILE,
    GROUPMEMBENCH_QA_PROFILE,
    HALUMEM_EVAL_PROFILE,
    HALUMEM_QA_PROFILE,
    GroupMemBenchProtocol,
    HaluMemProtocol,
)
from mem_eval.model_access.dataset_protocols.daily_v1_zh import (
    DAILY_ZH_QA_PROFILE,
    LIFEBENCH_ZH_EVAL_PROFILE,
    PERLTQA_ZH_EVAL_PROFILE,
    TIMLMEMBENCH_ZH_EVAL_PROFILE,
    LifeBenchZhProtocol,
    PerLTQAZhProtocol,
    TimlMemBenchZhProtocol,
)


def _make_query(
    *,
    profile_id: str,
    qa_profile: str,
    references: tuple[str, ...] = ("Paris",),
    metadata: dict[str, object] | None = None,
) -> QueryCase:
    return QueryCase(
        query_id="q1",
        history_id="h1",
        question="Where did Ada go?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single",
        response_contract=ResponseContract.OPEN_ENDED,
        question_time="2025-05-01",
        evaluation=EvaluationSpec(
            profile_id=profile_id,
            qa_prompt_profile_id=qa_profile,
            reference_answers=references,
            metadata=metadata or {},
        ),
    )


class DailyV1ExtendedProtocolTests(unittest.TestCase):
    def test_groupmembench_and_halumem_protocols(self) -> None:
        gmb = GroupMemBenchProtocol()
        query = _make_query(
            profile_id=GROUPMEMBENCH_EVAL_PROFILE,
            qa_profile=GROUPMEMBENCH_QA_PROFILE,
        )
        answer_input = gmb.build_answer_input(query, ["Alice said Paris."])
        self.assertIn("Alice said Paris.", answer_input.prompt.messages[0].content)
        parsed = gmb.parse_answer("<think>x</think>\nANSWER: Paris")
        self.assertEqual(parsed.answer, "Paris")
        plan = gmb.build_judge_plan(query, parsed)
        result = gmb.parse_judge_results(
            query, parsed, plan, ('{"verdict":"Correct","reasoning":"ok"}',)
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.metadata["verdict"], "Correct")

        halu = HaluMemProtocol()
        h_query = _make_query(
            profile_id=HALUMEM_EVAL_PROFILE,
            qa_profile=HALUMEM_QA_PROFILE,
            metadata={"evidence": [{"memory_content": "Ada visited Paris"}]},
        )
        h_plan = halu.build_judge_plan(h_query, parsed)
        h_result = halu.parse_judge_results(
            h_query,
            parsed,
            h_plan,
            ('{"verdict":"Hallucination","reasoning":"wrong"}',),
        )
        self.assertFalse(h_result.passed)
        self.assertEqual(h_result.metadata["halumem_hallucination"], 1.0)

    def test_chinese_extended_protocols(self) -> None:
        life = LifeBenchZhProtocol()
        l_query = _make_query(
            profile_id=LIFEBENCH_ZH_EVAL_PROFILE,
            qa_profile=DAILY_ZH_QA_PROFILE,
            metadata={
                "score_points": [
                    {"description": "地点", "score": 2.0},
                    {"description": "时间", "score": 1.0},
                ]
            },
        )
        parsed = life.parse_answer("答案：巴黎")
        self.assertEqual(parsed.answer, "巴黎")
        l_plan = life.build_judge_plan(l_query, parsed)
        l_res = life.parse_judge_results(
            l_query,
            parsed,
            l_plan,
            ('{"reasoning":"部分命中","hits":[true,false]}',),
        )
        self.assertAlmostEqual(l_res.score, 2.0 / 3.0)
        self.assertTrue(l_res.passed)

        perlt = PerLTQAZhProtocol()
        p_query = _make_query(
            profile_id=PERLTQA_ZH_EVAL_PROFILE,
            qa_profile=DAILY_ZH_QA_PROFILE,
        )
        p_plan = perlt.build_judge_plan(p_query, parsed)
        p_res = perlt.parse_judge_results(
            p_query, parsed, p_plan, ('{"label":"CORRECT","reasoning":"一致"}',)
        )
        self.assertTrue(p_res.passed)

        timl = TimlMemBenchZhProtocol()
        t_query = _make_query(
            profile_id=TIMLMEMBENCH_ZH_EVAL_PROFILE,
            qa_profile=DAILY_ZH_QA_PROFILE,
            metadata={"answer_policy": "abstain", "forbidden_answers": ["secret"]},
        )
        t_plan = timl.build_judge_plan(t_query, parsed)
        t_res = timl.parse_judge_results(
            t_query, parsed, t_plan, ('{"label":"WRONG","reasoning":"违规"}',)
        )
        self.assertFalse(t_res.passed)
        self.assertEqual(t_res.metadata["answer_policy"], "abstain")


if __name__ == "__main__":
    unittest.main()
