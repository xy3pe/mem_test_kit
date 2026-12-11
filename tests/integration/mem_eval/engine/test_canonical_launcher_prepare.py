"""Integration tests for canonical launcher identity, selection, seeds, and preparation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mem_eval.common.contracts.dataset_types import DatasetScope
from mem_eval.common.contracts.qa_prompt_profiles import DAILY_NATIVE_PROFILE_ID
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.launcher import (
    CanonicalLauncherError,
    JobEnvironmentSpec,
    build_job_environment,
    canonical_run_identity_from_payload,
    comparison_cutoffs,
    history_build_path,
    history_subset,
    query_manifest_sha256,
    selection_digest,
    smoke_selection,
    source_queries,
    validate_frozen_selection,
)
from mem_eval.engine.workers.canonical_worker import (
    DATELESS_OBSERVATION_DATE,
    load_memory_config,
    seeds_from_history,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from tests.integration.mem_eval.engine._launcher_helpers import (
    EVALUATOR_COMPARISON_CONFIG,
    jiuwen_config_runtime,
    make_launcher,
    make_selection,
)


class CanonicalLauncherPrepareTests(unittest.TestCase):
    """Verify frozen identity, selection validation, seed normalization, and job enqueueing."""

    def test_identity_binds_method_fingerprint_to_selection_manifest(self) -> None:
        payload = {
            "method_fingerprint": "b" * 64,
            "runtime_deployment_id": "deployment-1",
            "method_manifest": {
                "protocol": {
                    "parameters": {
                        "sample_selection_sha256": "c" * 64,
                    }
                }
            },
        }
        identity = canonical_run_identity_from_payload(
            payload,
            run_id="run-1",
            attempt_id="1",
            selection_manifest_sha256="c" * 64,
        )
        self.assertEqual(identity.method_fingerprint, "b" * 64)
        with self.assertRaisesRegex(CanonicalLauncherError, "selection does not match"):
            canonical_run_identity_from_payload(
                payload,
                run_id="run-1",
                attempt_id="1",
                selection_manifest_sha256="d" * 64,
            )

    def test_query_manifest_uses_source_then_query_id_order(self) -> None:
        source_a = make_selection("source_a")
        source_b = make_selection("source_b")
        first = source_b.queries[0]
        second = replace(first, query_id="source_b:q2")
        source_b = replace(source_b, queries=(second, first))

        rows = source_queries({"source_b": source_b, "source_a": source_a})

        self.assertEqual(
            [(row["source_id"], row["query_id"]) for row in rows],
            [
                ("source_a", "source_a:q1"),
                ("source_b", "source_b:q1"),
                ("source_b", "source_b:q2"),
            ],
        )

    def test_smoke_selection_keeps_one_evidence_turn_and_query(self) -> None:
        source = make_selection("source_a")
        history = source.histories[0]
        noise = replace(
            history.events[0],
            event_id="source_a:h1:e2",
            turn_id="e2",
            content="Ada also likes tea.",
        )
        source = replace(
            source,
            histories=(replace(history, events=(noise, history.events[0])),),
        )

        selected = smoke_selection(
            {"source_a": source},
            source_id="source_a",
            history_events=1,
            queries=1,
        )

        self.assertEqual(len(selected["source_a"].histories), 1)
        self.assertEqual(
            selected["source_a"].histories[0].events[0].event_id,
            "source_a:h1:e1",
        )
        self.assertEqual(len(selected["source_a"].queries), 1)

    def test_job_store_names_are_isolated_by_run(self) -> None:
        first = build_job_environment(
            JobEnvironmentSpec(run_id="run-a", history_id="history-1", sample_id=0, attempt=1)
        )
        second = build_job_environment(
            JobEnvironmentSpec(run_id="run-b", history_id="history-1", sample_id=0, attempt=1)
        )

        self.assertNotEqual(first["ES_FULLTEXT_INDEX"], second["ES_FULLTEXT_INDEX"])
        self.assertNotEqual(
            first["MEM_EVAL_MILVUS_COLLECTION"], second["MEM_EVAL_MILVUS_COLLECTION"]
        )

    def test_history_seed_enables_infer_for_every_turn(self) -> None:
        payload = {
            "history": {
                "history_id": "history-1",
                "dataset_id": "source_a",
                "source_version": "source-v1",
                "context_profile_id": "full",
                "scope_org": "source_a",
                "scope_user": "history-1",
                "events": [
                    {
                        "event_id": "event-1",
                        "turn_id": "turn-1",
                        "session_id": "session-1",
                        "role": "user",
                        "content": "Paris is the capital of France.",
                        "metadata": {"infer": True, "procedural": True, "middle": True},
                    }
                ],
                "metadata": {},
            },
            "queries": [],
        }
        scope = DatasetScope(org="run", user="history-1")
        seeds = seeds_from_history(payload, scope, infer=True)

        self.assertIs(seeds[0].metadata["infer"], True)
        self.assertNotIn("retain_source", seeds[0].metadata)

        raw_seeds = seeds_from_history(payload, scope, infer=False)
        self.assertIs(raw_seeds[0].metadata["infer"], False)
        self.assertNotIn("procedural", raw_seeds[0].metadata)
        self.assertNotIn("middle", raw_seeds[0].metadata)
        self.assertEqual(raw_seeds[0].content, seeds[0].content)
        self.assertEqual(seeds[0].metadata["observation_date"], DATELESS_OBSERVATION_DATE)

    def test_seeds_from_history_normalizes_timestamps_and_freezes_observation_date(self) -> None:
        payload = {
            "history": {
                "history_id": "history-dates",
                "dataset_id": "multi",
                "source_version": "multi-v1",
                "context_profile_id": "full",
                "scope_org": "multi",
                "scope_user": "history-dates",
                "events": [
                    {
                        "event_id": "e-beam",
                        "turn_id": "t1",
                        "session_id": "s1",
                        "role": "user",
                        "content": "beam event",
                        "timestamp": "March-03-2024",
                        "metadata": {},
                    },
                    {
                        "event_id": "e-naive",
                        "turn_id": "t2",
                        "session_id": "s1",
                        "role": "user",
                        "content": "halumem/locomo naive iso",
                        "timestamp": "2025-09-04T06:02:20",
                        "metadata": {},
                    },
                    {
                        "event_id": "e-aware",
                        "turn_id": "t3",
                        "session_id": "s1",
                        "role": "user",
                        "content": "timlmembench aware iso",
                        "timestamp": "2025-05-08T10:12:00+08:00",
                        "metadata": {},
                    },
                    {
                        "event_id": "e-explicit",
                        "turn_id": "t4",
                        "session_id": "s1",
                        "role": "user",
                        "content": "longmemeval explicit obs_date",
                        "timestamp": "2023-06-07T14:20:00",
                        "metadata": {"observation_date": "2023-06-06"},
                    },
                    {
                        "event_id": "e-dateless",
                        "turn_id": "t5",
                        "session_id": "s1",
                        "role": "user",
                        "content": "personamem/perltqa dateless",
                        "timestamp": None,
                        "metadata": {},
                    },
                ],
                "metadata": {},
            },
            "queries": [],
        }
        seed_list = seeds_from_history(
            payload,
            DatasetScope(org="run", user="history-dates"),
            infer=True,
        )
        seeds = {seed.key: seed for seed in seed_list}

        beam_dt = seeds["e-beam"].occurred_at
        self.assertIsNotNone(beam_dt)
        if beam_dt is None:
            self.fail("expected beam timestamp to parse")
        self.assertIsNotNone(beam_dt.utcoffset())
        self.assertEqual(seeds["e-beam"].metadata["observation_date"], "2024-03-03")

        naive_dt = seeds["e-naive"].occurred_at
        self.assertIsNotNone(naive_dt)
        if naive_dt is None:
            self.fail("expected naive ISO timestamp to parse")
        self.assertIsNotNone(naive_dt.utcoffset())
        self.assertEqual(seeds["e-naive"].metadata["observation_date"], "2025-09-04")

        aware_dt = seeds["e-aware"].occurred_at
        self.assertIsNotNone(aware_dt)
        if aware_dt is None:
            self.fail("expected aware ISO timestamp to parse")
        aware_offset = aware_dt.utcoffset()
        self.assertIsNotNone(aware_offset)
        if aware_offset is None:
            self.fail("expected aware ISO timestamp to retain UTC offset")
        self.assertEqual(aware_offset.total_seconds(), 8 * 3600)
        self.assertEqual(seeds["e-aware"].metadata["observation_date"], "2025-05-08")

        explicit_dt = seeds["e-explicit"].occurred_at
        self.assertIsNotNone(explicit_dt)
        if explicit_dt is None:
            self.fail("expected explicit obs_date timestamp to parse")
        self.assertIsNotNone(explicit_dt.utcoffset())
        self.assertEqual(seeds["e-explicit"].metadata["observation_date"], "2023-06-06")

        self.assertIsNone(seeds["e-dateless"].occurred_at)
        self.assertEqual(
            seeds["e-dateless"].metadata["observation_date"],
            DATELESS_OBSERVATION_DATE,
        )

    def test_prepare_enqueues_history_and_query_jobs_idempotently(self) -> None:
        selections = {
            "source_a": make_selection("source_a"),
            "source_b": make_selection("source_b"),
        }
        manifest = {
            "selection_key": "full-fixture-v1",
            "selection_digest": selection_digest(selections),
            "query_manifest_sha256": query_manifest_sha256(selections),
            "sources": {
                source_id: {
                    "bundle_sha256": canonical_sha256(bundle),
                    "history_count": len(bundle.histories),
                    "query_count": len(bundle.queries),
                }
                for source_id, bundle in selections.items()
            },
        }
        validate_frozen_selection(selections, manifest)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_store = RunStore(root / "runtime/run_store.sqlite3")
            launcher = make_launcher(
                experiment_root=root,
                run_store=run_store,
                artifact_store=ArtifactStore(root / "artifacts"),
                selections=selections,
                workers=2,
            )

            first = launcher.prepare()
            second = launcher.prepare()

            self.assertEqual(first.enqueued, 4)
            self.assertEqual(second.enqueued, 0)
            snapshot = EvaluationJobStore(run_store).snapshot("run-1")
            self.assertEqual(snapshot.queued, 4)
            self.assertEqual(snapshot.running, 0)
            selection_file = root / "artifacts/canonical/selection.json"
            self.assertTrue(selection_file.is_file())
            selection_payload = json.loads(selection_file.read_text(encoding="utf-8"))
            for source_id in selections:
                self.assertEqual(
                    selection_payload["source_summaries"][source_id]["qa_prompt_profile_ids"],
                    [DAILY_NATIVE_PROFILE_ID],
                )
            for bundle in selections.values():
                history = bundle.histories[0]
                history_path = first.artifacts.history_paths[history.history_id]
                self.assertTrue((root / "artifacts" / history_path).is_file())
                query = bundle.queries[0]
                query_payload = json.loads(
                    (root / "artifacts" / first.artifacts.query_paths[query.query_id]).read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(
                    query_payload["query"]["evaluation"]["qa_prompt_profile_id"],
                    DAILY_NATIVE_PROFILE_ID,
                )
                self.assertTrue(history_build_path(history.history_id).startswith("canonical/"))

    def test_history_subset_preserves_only_requested_histories_and_queries(self) -> None:
        selections = {
            "source_a": make_selection("source_a"),
            "source_b": make_selection("source_b"),
        }
        subset = history_subset(selections, ("source_b:h1",))
        self.assertEqual(tuple(subset), ("source_b",))
        self.assertEqual(
            [history.history_id for history in subset["source_b"].histories],
            ["source_b:h1"],
        )
        self.assertEqual(
            [query.query_id for query in subset["source_b"].queries],
            ["source_b:q1"],
        )
        self.assertEqual(
            subset["source_b"].diagnostics.actual_query_count_by_family,
            {"single_fact_recall": 1},
        )
        with self.assertRaisesRegex(CanonicalLauncherError, "history is not selected"):
            history_subset(selections, ("missing",))

    def test_frozen_selection_mismatch_fails_closed(self) -> None:
        selections = {"source_a": make_selection("source_a")}
        with self.assertRaises(CanonicalLauncherError):
            validate_frozen_selection(
                selections,
                {
                    "selection_key": "daily-v1",
                    "selection_digest": "0" * 64,
                    "query_manifest_sha256": query_manifest_sha256(selections),
                    "sources": {},
                },
            )

    def test_comparison_cutoffs_follow_frozen_evaluator_config(self) -> None:
        with patch.dict(
            os.environ,
            {"CANONICAL_EVALUATOR_CONFIG": str(EVALUATOR_COMPARISON_CONFIG)},
            clear=False,
        ):
            self.assertEqual(comparison_cutoffs(), (100,))

    def test_canonical_rewrite_false_is_a_boolean_after_environment_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as directory, jiuwen_config_runtime():
            path = Path(directory) / "memory.yml"
            path.write_text(
                "memory_api:\n"
                "  globals: {add_infer: true}\n"
                "  query_parser:\n"
                "    default:\n"
                "      target: simple\n"
                '      params: {rewrite_enabled: "${QUERY_REWRITE_ENABLED:-false}"}\n',
                encoding="utf-8",
            )
            for value in ("false", "true"):
                with (
                    self.subTest(value=value),
                    patch.dict(os.environ, {"QUERY_REWRITE_ENABLED": value}),
                ):
                    _, payload = load_memory_config(path)
                    self.assertIs(
                        payload["query_parser"]["default"]["params"]["rewrite_enabled"],
                        value == "true",
                    )


if __name__ == "__main__":
    unittest.main()
