import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from template.evaluation.benchmark.longmemeval_adapter import LongMemEvalDataset
from template.evaluation.benchmark.longmemeval_source import LongMemEvalSource
from template.evaluation.benchmark.source import SourceSelectionRequest
from template.evaluation.control.history_query_scheduler import (
    HistoryQueryScheduler,
    HistoryQueryWorkerOutcome,
    HistoryQueryWorkerPool,
)
from template.evaluation.contracts.benchmark import TaskFamily
from template.evaluation.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from template.evaluation.model_access.dataset_protocols.qa_prompt_profiles import (
    DAILY_NATIVE_PROFILE_ID,
)
from template.evaluation.storage.evaluation_jobs import EvaluationJobStore
from template.evaluation.storage.run_store import RunStore


NOW = datetime(2026, 11, 12, tzinfo=timezone.utc)


class NewEvaluationCoreFlowTests(unittest.TestCase):
    def test_select_schedule_and_resolve_without_model_or_sut(self):
        fixture = Path("template/evaluation/smoke_test/longmemeval_mini.json")
        dataset = LongMemEvalDataset(path=str(fixture), top_k=200, answer_cutoff=50)
        source = LongMemEvalSource(
            source_version="fixture-v1",
            datasets={"longmemeval_s": dataset},
        )
        selected = source.materialize(
            SourceSelectionRequest(
                "longmemeval_s",
                {"single_fact_recall": 1, "abstention": 1},
                "campaign-1",
                {
                    "evaluation_profile": "longmemeval-cleaned-2025-09",
                    "qa_prompt_profile": DAILY_NATIVE_PROFILE_ID,
                },
            )
        )
        queries = {query.query_id: query for query in selected.queries}
        with tempfile.TemporaryDirectory() as directory:
            run_store = RunStore(Path(directory) / "run.sqlite3")
            run_store.register_run("run-1", "a" * 64, "deploy", "1", now=NOW)
            scheduler = HistoryQueryScheduler(
                "run-1",
                EvaluationJobStore(run_store),
            )
            self.assertEqual(scheduler.enqueue_bundle(selected, now=NOW), 4)
            resolved = []

            def execute(job):
                if job.kind == "query_eval":
                    protocol, _binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
                        queries[job.query_id],
                        source_id="longmemeval",
                    )
                    resolved.append(
                        (
                            queries[job.query_id].canonical_family,
                            protocol.protocol_id,
                        )
                    )
                return HistoryQueryWorkerOutcome("succeeded")

            result = HistoryQueryWorkerPool(
                scheduler,
                execute,
                workers=1,
                lease_seconds=30,
                poll_seconds=0.01,
            ).run()
            self.assertEqual(result.succeeded, 4)
            self.assertEqual(
                resolved,
                [
                    (
                        TaskFamily.SINGLE_FACT_RECALL,
                        "longmemeval.cleaned-2025-09.v2",
                    ),
                    (
                        TaskFamily.ABSTENTION,
                        "longmemeval.cleaned-2025-09.v2",
                    ),
                ],
            )


if __name__ == "__main__":
    unittest.main()
