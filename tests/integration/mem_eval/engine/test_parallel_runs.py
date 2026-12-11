"""Integration tests for isolated parallel runs and campaign worker budgets."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from mem_eval.engine.campaign import (
    CampaignPolicy,
    CampaignRun,
    apply_campaign_plan,
    plan_campaign,
)
from mem_eval.engine.scheduler import EnqueueOptions, Scheduler, SchedulerPolicy
from mem_eval.storage.run_store import RunStore

NOW = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
HASH = "a" * 64


class ParallelRunsTests(unittest.TestCase):
    """Verify campaign budget distribution and run-local pause isolation."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.stores: dict[str, RunStore] = {}
        self.schedulers: dict[str, Scheduler] = {}
        for run_id in ("baseline", "feature"):
            store = RunStore(Path(self.temporary.name) / run_id / "run.sqlite3")
            store.register_run(run_id, "b" * 64, "deployment", "1", now=NOW)
            scheduler = Scheduler(store, run_id)
            scheduler.configure(
                SchedulerPolicy(
                    max_workers=1,
                    queue_limit=10,
                    priority=100,
                    max_attempts=1,
                    now=NOW,
                )
            )
            scheduler.enqueue((1, 2), payload_sha256=HASH, options=EnqueueOptions(now=NOW))
            self.stores[run_id] = store
            self.schedulers[run_id] = scheduler

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_campaign_budget_is_applied_per_run(self) -> None:
        runs = tuple(
            CampaignRun(
                run_id=run_id,
                priority=100,
                requested_workers=4,
                cache_ready=True,
                cache_hit_estimate=0.95,
                cold_cache_authorized=False,
                llm_gateway_url="http://127.0.0.1:18081/v1",
                embedding_gateway_url="http://127.0.0.1:18082/v1",
            )
            for run_id in self.stores
        )
        plan = plan_campaign(runs, CampaignPolicy(max_active_runs=2, total_workers=5))
        apply_campaign_plan(plan, self.stores, now=NOW)
        self.assertEqual(
            {run_id: self.schedulers[run_id].status().max_workers for run_id in self.schedulers},
            dict(plan.per_run_workers),
        )

    def test_pausing_one_run_does_not_change_another(self) -> None:
        baseline = self.schedulers["baseline"]
        feature = self.schedulers["feature"]
        baseline.pause(now=NOW)
        self.assertEqual(baseline.status().state, "paused")
        self.assertEqual(feature.status().state, "running")
        self.assertIsNotNone(feature.claim("feature-worker", lease_seconds=30, now=NOW))
        self.assertIsNone(baseline.claim("baseline-worker", lease_seconds=30, now=NOW))


if __name__ == "__main__":
    unittest.main()
