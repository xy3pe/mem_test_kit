import unittest

from template.evaluation.control.campaign import (
    CampaignPolicy,
    CampaignRun,
    plan_campaign,
)


def run(
    run_id,
    *,
    priority=100,
    workers=8,
    cache_ready=True,
    cache_hit=0.9,
    cold=False,
):
    return CampaignRun(
        run_id=run_id,
        priority=priority,
        requested_workers=workers,
        cache_ready=cache_ready,
        cache_hit_estimate=cache_hit,
        cold_cache_authorized=cold,
        llm_gateway_url="http://127.0.0.1:18081/v1",
        embedding_gateway_url="http://127.0.0.1:18082/v1",
    )


class CampaignAdmissionTests(unittest.TestCase):
    def test_budgets_obey_active_total_and_per_run_limits(self):
        plan = plan_campaign(
            (
                run("baseline", priority=300, workers=10),
                run("feature", priority=200, workers=10),
                run("variant", priority=100, workers=10),
            ),
            CampaignPolicy(max_active_runs=2, total_workers=9),
        )
        self.assertEqual(plan.per_run_workers, {"baseline": 5, "feature": 4})
        self.assertEqual(plan.total_workers, 9)
        self.assertEqual(
            [item.run_id for item in plan.rejected], ["variant"]
        )
        self.assertEqual(plan.rejected[0].reason, "active_run_limit")

    def test_total_worker_limit_never_admits_zero_worker_run(self):
        plan = plan_campaign(
            (run("baseline", priority=200), run("feature", priority=100)),
            CampaignPolicy(max_active_runs=2, total_workers=1),
        )
        self.assertEqual(plan.per_run_workers, {"baseline": 1})
        self.assertEqual(plan.total_workers, 1)
        self.assertEqual(
            [(item.run_id, item.reason) for item in plan.rejected],
            [("feature", "total_worker_limit")],
        )

    def test_all_runs_must_share_gateways(self):
        other = CampaignRun(
            run_id="other",
            priority=100,
            requested_workers=1,
            cache_ready=True,
            cache_hit_estimate=0.9,
            cold_cache_authorized=False,
            llm_gateway_url="http://127.0.0.1:28081/v1",
            embedding_gateway_url="http://127.0.0.1:18082/v1",
        )
        plan = plan_campaign(
            (run("baseline"), other),
            CampaignPolicy(max_active_runs=2, total_workers=4),
        )
        self.assertEqual([item.run_id for item in plan.admitted], ["baseline"])
        self.assertEqual(plan.rejected[0].reason, "gateway_mismatch")

    def test_unknown_or_cold_cache_fails_closed_without_authorization(self):
        plan = plan_campaign(
            (
                run("unknown", cache_ready=False),
                run("cold", cache_hit=0.0, cold=False),
                run("authorized", cache_hit=0.0, cold=True),
            ),
            CampaignPolicy(max_active_runs=4, total_workers=8),
        )
        self.assertEqual(
            [(item.run_id, item.reason) for item in plan.rejected],
            [("unknown", "cache_coverage_unknown"), ("cold", "cold_cache_not_authorized")],
        )
        self.assertEqual([item.run_id for item in plan.admitted], ["authorized"])
        self.assertTrue(plan.admitted[0].cold_cache_authorized)


if __name__ == "__main__":
    unittest.main()
