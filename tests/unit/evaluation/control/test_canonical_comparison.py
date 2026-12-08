import json
import tempfile
import unittest
from pathlib import Path

from template.evaluation.control.canonical_comparison import (
    ArmSpec,
    CanonicalComparisonError,
    build_canonical_comparison,
    render_markdown,
)


def _report(
    *,
    run_id: str,
    feature_arm: str,
    recall: float,
    primary: float,
    context_tokens: int,
    selection_digest: str = "a" * 64,
) -> dict:
    return {
        "schema_version": 3,
        "report_kind": "canonical_memory_evaluation",
        "query_count": 1,
        "query_cutoff_count": 1,
        "status_counts": {"succeeded": 1},
        "campaign": {
            "run_id": run_id,
            "method_fingerprint": run_id + "-fingerprint",
            "deployment_id": "deployment",
            "selection_digest": selection_digest,
            "query_manifest_sha256": "b" * 64,
            "frozen_manifest_sha256": "c" * 64,
        },
        "groups": [
            {
                "source_id": "longmemeval",
                "canonical_family": "single_fact_recall",
                "feature_arm": feature_arm,
                "top_k": 100,
                "metrics": {
                    "status_counts": {"succeeded": 1},
                    "retrieval_query_count": 1,
                    "qa_query_count": 1,
                    "graded_retrieval_count": 1,
                    "event_metrics": {
                        "recall@100": recall,
                        "precision@100": recall / 100,
                        "hit@100": 1.0,
                    },
                    "session_metrics": {"session_recall@100": None},
                    "primary_score": {
                        "name": "semantic_accuracy",
                        "value": primary,
                    },
                    "extra_metrics": {
                        "answer_context_tokens": {
                            "count": 1,
                            "mean": context_tokens,
                        },
                        "returned_text_tokens": {
                            "count": 1,
                            "mean": context_tokens,
                        },
                        "memory_retrieval_e2e_wall_ms": {
                            "count": 1,
                            "mean": 10.0,
                        },
                        "storage_recall_wall_ms": {
                            "count": 1,
                            "mean": 5.0,
                        },
                    },
                    "latency_ms": {"p50": 20.0},
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "total_tokens": 12,
                    },
                    "cache": {"upstream_requests": 2},
                },
            }
        ],
        "extra": {
            "add": {
                "longmemeval": {
                    "history_count": 1,
                    "turn_count": 1,
                    "history_wall_ms": {"p50": 100.0},
                    "turn_wall_ms": {"p50": 100.0},
                    "usage": {
                        "embedding": {
                            "upstream": {
                                "attempts": 1,
                                "total_tokens": 3,
                            }
                        },
                        "extract": {
                            "upstream": {
                                "attempts": 1,
                                "total_tokens": 7,
                            }
                        },
                    },
                }
            },
            "reuse": {},
            "query_costs": {
                "observed_query_count": 1,
                "missing_query_count": 0,
                "by_stage": {
                    "query_rewrite": {
                        "attempts": 1,
                        "prompt_tokens": 5,
                        "completion_tokens": 1,
                        "total_tokens": 6,
                    }
                },
            },
        },
    }


class CanonicalComparisonTests(unittest.TestCase):
    def test_audited_costs_stay_with_their_raw_family(self):
        with tempfile.TemporaryDirectory() as directory:
            specs = []
            for name in ("A", "B"):
                root = Path(directory) / name
                report = _report(
                    run_id=name,
                    feature_arm=name,
                    recall=0.5,
                    primary=0.5,
                    context_tokens=10,
                )
                first = report["groups"][0]
                first["raw_family"] = "single-session-user"
                second = json.loads(json.dumps(first))
                second["raw_family"] = "single-session-assistant"
                report["groups"].append(second)
                report["query_count"] = 2
                report["query_cutoff_count"] = 2
                report["status_counts"] = {"succeeded": 2}
                report_path = root / "experiment/report.json"
                report_path.parent.mkdir(parents=True)
                report_path.write_text(json.dumps(report), encoding="utf-8")
                query_root = root / "artifacts/canonical/queries"
                query_root.mkdir(parents=True)
                audit_rows = []
                for query_id, family, tokens, cache in (
                    ("q1", "single-session-user", 10, "hit"),
                    ("q2", "single-session-assistant", 30, "miss"),
                ):
                    (query_root / f"{query_id}.json").write_text(
                        json.dumps({
                            "source_id": "longmemeval",
                            "query": {
                                "query_id": query_id,
                                "canonical_family": "single_fact_recall",
                                "raw_family": family,
                            },
                        }),
                        encoding="utf-8",
                    )
                    audit_rows.append({
                        "event": "model_call_attempt",
                        "query_id": query_id,
                        "stage": "answer",
                        "status": "success",
                        "cache_status": cache,
                        "usage": {
                            "prompt_tokens": tokens,
                            "completion_tokens": 1,
                            "total_tokens": tokens + 1,
                        },
                    })
                audit_path = (
                    root
                    / "experiment/canonical-worker/query_eval/job/api_audit.jsonl"
                )
                audit_path.parent.mkdir(parents=True)
                audit_path.write_text(
                    "\n".join(json.dumps(row) for row in audit_rows) + "\n",
                    encoding="utf-8",
                )
                specs.append(ArmSpec(name, report_path))

            output = build_canonical_comparison(specs)

        groups = {group["raw_family"]: group for group in output["groups"]}
        for name in ("A", "B"):
            user = groups["single-session-user"]["arms"][name]
            assistant = groups["single-session-assistant"]["arms"][name]
            self.assertEqual(user["query_total_tokens"], 11)
            self.assertEqual(user["query_upstream_requests"], 0)
            self.assertEqual(assistant["query_total_tokens"], 31)
            self.assertEqual(assistant["query_upstream_requests"], 1)
        for arm in output["arms"]:
            self.assertEqual(
                arm["cost"]["query_costs"]["by_stage"]["answer"]["total_tokens"],
                42,
            )

    def test_preserves_raw_family_split_within_canonical_family(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = {}
            for name in ("A", "B"):
                payload = _report(
                    run_id=name,
                    feature_arm=name,
                    recall=0.5,
                    primary=0.5,
                    context_tokens=10,
                )
                first = payload["groups"][0]
                first["raw_family"] = "event_ordering"
                second = json.loads(json.dumps(first))
                second["raw_family"] = "temporal_reasoning"
                second["metrics"]["primary_score"]["name"] = "beam_rubric_mean"
                payload["groups"].append(second)
                path = root / f"{name}.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                paths[name] = path

            output = build_canonical_comparison(
                [ArmSpec(name, path) for name, path in paths.items()]
            )

        self.assertEqual(
            [group["raw_family"] for group in output["groups"]],
            ["event_ordering", "temporal_reasoning"],
        )
        self.assertTrue(
            all(group["top_k"] == 100 for group in output["groups"])
        )

    def test_builds_paired_effects_and_cost_without_mixing_arm_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = {}
            for name, recall, primary, tokens in (
                ("A", 0.5, 0.4, 100),
                ("B", 0.7, 0.6, 120),
                ("C", 0.2, 0.1, 80),
            ):
                path = root / name / "report.json"
                path.parent.mkdir()
                payload = _report(
                    run_id=name,
                    feature_arm=name,
                    recall=recall,
                    primary=primary,
                    context_tokens=tokens,
                )
                if name == "B":
                    payload["extra"]["reuse"] = {
                        "by_source": {
                            "longmemeval": {
                                "history_count": 1,
                                "inherited_history_wall_ms": {"p50": 100.0},
                                "inherited_usage": payload["extra"]["add"][
                                    "longmemeval"
                                ]["usage"],
                            }
                        }
                    }
                path.write_text(
                    json.dumps(payload),
                    encoding="utf-8",
                )
                paths[name] = path

            output = build_canonical_comparison(
                [ArmSpec(name, path) for name, path in paths.items()]
            )

        group = output["groups"][0]
        self.assertEqual(set(group["arms"]), {"A", "B", "C"})
        self.assertAlmostEqual(
            group["deltas"]["A->B"]["event_recall"], 0.2
        )
        self.assertAlmostEqual(
            group["deltas"]["B->C"]["primary_metric_value"], -0.5
        )
        self.assertEqual(
            group["arms"]["B"]["cost"]["add_by_source"]["longmemeval"][
                "usage"
            ]["embedding_total_tokens"],
            3,
        )
        self.assertEqual(
            group["arms"]["B"]["cost"]["add_by_source"]["longmemeval"][
                "usage"
            ]["construction_llm_total_tokens"],
            7,
        )
        markdown = render_markdown(output)
        self.assertIn("Canonical arm comparison", markdown)
        self.assertIn("A->B", markdown)
        self.assertIn("| B | inherited | longmemeval |", markdown)

    def test_rejects_reports_with_different_selection_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "a.json"
            second = root / "b.json"
            first.write_text(
                json.dumps(
                    _report(
                        run_id="A",
                        feature_arm="A",
                        recall=0.5,
                        primary=0.5,
                        context_tokens=1,
                    )
                ),
                encoding="utf-8",
            )
            second.write_text(
                json.dumps(
                    _report(
                        run_id="B",
                        feature_arm="B",
                        recall=0.5,
                        primary=0.5,
                        context_tokens=1,
                        selection_digest="d" * 64,
                    )
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                CanonicalComparisonError, "selection_digest differs"
            ):
                build_canonical_comparison(
                    [ArmSpec("A", first), ArmSpec("B", second)]
                )

    def test_raw_query_audit_reconciles_stage_tokens_for_old_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            roots = {}
            for name, answer_tokens in (("A", 4), ("B", 5)):
                root = base / name
                report_path = root / "experiment/report.json"
                report_path.parent.mkdir(parents=True)
                report = _report(
                    run_id=name,
                    feature_arm=name,
                    recall=0.5,
                    primary=0.5,
                    context_tokens=10,
                )
                report["extra"]["query_costs"] = {}
                report_path.write_text(
                    json.dumps(report),
                    encoding="utf-8",
                )
                query_path = root / "artifacts/canonical/queries/q1.json"
                query_path.parent.mkdir(parents=True)
                query_path.write_text(
                    json.dumps(
                        {
                            "source_id": "longmemeval",
                            "query": {
                                "query_id": "q1",
                                "canonical_family": "single_fact_recall",
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                audit_path = (
                    root
                    / "experiment/canonical-worker/query_eval/job/api_audit.jsonl"
                )
                audit_path.parent.mkdir(parents=True)
                audit_path.write_text(
                    "\n".join(
                        json.dumps(row)
                        for row in (
                            {
                                "event": "model_call_attempt",
                                "query_id": "q1",
                                "stage": "embedding",
                                "status": "success",
                                "cache_status": "miss",
                                "elapsed_ms": 2.0,
                                "usage": {
                                    "prompt_tokens": 3,
                                    "completion_tokens": 0,
                                    "total_tokens": 3,
                                },
                            },
                            {
                                "event": "model_call_attempt",
                                "query_id": "q1",
                                "stage": "answer",
                                "status": "success",
                                "cache_status": "hit",
                                "elapsed_ms": 1.0,
                                "usage": {
                                    "prompt_tokens": answer_tokens,
                                    "completion_tokens": 1,
                                    "total_tokens": answer_tokens + 1,
                                },
                            },
                        )
                    )
                    + "\n",
                    encoding="utf-8",
                )
                roots[name] = root

            output = build_canonical_comparison(
                [
                    ArmSpec("A", roots["A"] / "experiment"),
                    ArmSpec("B", roots["B"] / "experiment"),
                ]
            )

        self.assertEqual(
            output["arms"][0]["cost"]["query_costs"]["by_stage"][
                "embedding"
            ]["total_tokens"],
            3,
        )
        self.assertEqual(
            output["groups"][0]["arms"]["A"]["query_total_tokens"], 8
        )
        self.assertEqual(
            output["groups"][0]["arms"]["A"]["query_upstream_requests"], 1
        )

    def test_comparison_flags_not_comparable_due_to_cache_and_exposes_upstream_latency(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            arm_a = _report(
                run_id="A",
                feature_arm="A",
                recall=0.5,
                primary=0.5,
                context_tokens=10,
            )
            arm_b = _report(
                run_id="B",
                feature_arm="B",
                recall=0.6,
                primary=0.6,
                context_tokens=10,
            )
            arm_a["groups"][0]["metrics"].update(
                {
                    "cache": {"counts": {"bypass": 10}, "hit_rate": 0.0, "upstream_requests": 10},
                    "cache_hit_rate": 0.0,
                    "latency_ms": {"count": 10, "p50": 200.0},
                    "wall_latency_ms": {"count": 10, "p50": 200.0},
                    "upstream_latency_ms": {"count": 10, "p50": 200.0},
                    "upstream_sample_count": 10,
                }
            )
            arm_b["groups"][0]["metrics"].update(
                {
                    "cache": {
                        "counts": {"hit": 5, "miss": 5},
                        "hit_rate": 0.5,
                        "upstream_requests": 5,
                    },
                    "cache_hit_rate": 0.5,
                    "latency_ms": {"count": 10, "p50": 50.0},
                    "wall_latency_ms": {"count": 10, "p50": 50.0},
                    "upstream_latency_ms": {"count": 5, "p50": 190.0},
                    "upstream_sample_count": 5,
                }
            )
            path_a = root / "a.json"
            path_b = root / "b.json"
            path_a.write_text(json.dumps(arm_a), encoding="utf-8")
            path_b.write_text(json.dumps(arm_b), encoding="utf-8")

            output = build_canonical_comparison(
                [ArmSpec("A", path_a), ArmSpec("B", path_b)]
            )
            group = output["groups"][0]
            self.assertEqual(group["arms"]["B"]["wall_latency_ms"], 50.0)
            self.assertEqual(group["arms"]["B"]["upstream_latency_ms"], 190.0)
            self.assertEqual(group["arms"]["B"]["upstream_sample_count"], 5)
            self.assertEqual(group["arms"]["B"]["cache_hit_rate"], 0.5)
            delta = group["deltas"]["A->B"]
            self.assertEqual(delta["wall_latency_ms"], -150.0)
            self.assertEqual(delta["upstream_latency_ms"], -10.0)
            self.assertEqual(
                delta["latency_comparability"]["status"],
                "not_comparable_due_to_cache",
            )
            self.assertFalse(delta["latency_comparability"]["comparable"])
            self.assertEqual(
                set(delta["latency_comparability"]["warnings"]),
                {"cache_hit_rate_nonzero", "cache_hit_rate_diff_exceeds_5pct"},
            )
            self.assertEqual(
                output["latency_comparability"]["A->B"]["status"],
                "not_comparable_due_to_cache",
            )
            md = render_markdown(output)
            self.assertIn("not_comparable_due_to_cache", md)
            self.assertIn("upstream ms (n)", md)

            # Both arms at 0% cache hit rate -> comparable.
            arm_b["groups"][0]["metrics"]["cache"] = {
                "counts": {"bypass": 10},
                "hit_rate": 0.0,
                "upstream_requests": 10,
            }
            arm_b["groups"][0]["metrics"]["cache_hit_rate"] = 0.0
            path_b.write_text(json.dumps(arm_b), encoding="utf-8")
            clean = build_canonical_comparison(
                [ArmSpec("A", path_a), ArmSpec("B", path_b)]
            )
            self.assertTrue(
                clean["groups"][0]["deltas"]["A->B"]["latency_comparability"][
                    "comparable"
                ]
            )
            self.assertEqual(
                clean["latency_comparability"]["A->B"]["status"], "comparable"
            )
            self.assertNotIn("not_comparable_due_to_cache", render_markdown(clean))

    def test_audited_partial_cache_hit_triggers_not_comparable_due_to_cache(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            roots = {}
            for name, rewrite_status in (("A", "bypass"), ("B", "hit")):
                root = base / name
                report_path = root / "experiment/report.json"
                report_path.parent.mkdir(parents=True)
                report = _report(
                    run_id=name,
                    feature_arm=name,
                    recall=0.5,
                    primary=0.5,
                    context_tokens=10,
                )
                # Query-level cache status looks 0% hit because answer bypassed.
                report["groups"][0]["metrics"]["cache"] = {
                    "counts": {"bypass": 1},
                    "hit_rate": 0.0,
                    "upstream_requests": 1,
                }
                report["groups"][0]["metrics"]["cache_hit_rate"] = 0.0
                report["extra"]["query_costs"] = {}
                report_path.write_text(json.dumps(report), encoding="utf-8")

                query_path = root / "artifacts/canonical/queries/q1.json"
                query_path.parent.mkdir(parents=True)
                query_path.write_text(
                    json.dumps(
                        {
                            "source_id": "longmemeval",
                            "query": {
                                "query_id": "q1",
                                "canonical_family": "single_fact_recall",
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                audit_path = (
                    root
                    / "experiment/canonical-worker/query_eval/job/api_audit.jsonl"
                )
                audit_path.parent.mkdir(parents=True)
                audit_path.write_text(
                    "\n".join(
                        json.dumps(row)
                        for row in (
                            {
                                "event": "model_call_attempt",
                                "query_id": "q1",
                                "stage": "query_rewrite",
                                "status": "success",
                                "cache_status": rewrite_status,
                                "elapsed_ms": 1.0 if rewrite_status == "hit" else 120.0,
                                "usage": {
                                    "prompt_tokens": 10,
                                    "completion_tokens": 5,
                                    "total_tokens": 15,
                                },
                            },
                            {
                                "event": "model_call_attempt",
                                "query_id": "q1",
                                "stage": "answer",
                                "status": "success",
                                "cache_status": "bypass",
                                "elapsed_ms": 200.0,
                                "usage": {
                                    "prompt_tokens": 20,
                                    "completion_tokens": 10,
                                    "total_tokens": 30,
                                },
                            },
                        )
                    )
                    + "\n",
                    encoding="utf-8",
                )
                roots[name] = root

            output = build_canonical_comparison(
                [
                    ArmSpec("A", roots["A"] / "experiment"),
                    ArmSpec("B", roots["B"] / "experiment"),
                ]
            )
            self.assertEqual(output["arms"][0]["cache_hit_rate"], 0.0)
            self.assertEqual(output["arms"][1]["cache_hit_rate"], 0.5)
            self.assertEqual(
                output["latency_comparability"]["A->B"]["status"],
                "not_comparable_due_to_cache",
            )
            self.assertEqual(
                output["groups"][0]["arms"]["B"]["cache_hit_rate"], 0.5
            )
            self.assertEqual(
                output["groups"][0]["deltas"]["A->B"]["latency_comparability"][
                    "status"
                ],
                "not_comparable_due_to_cache",
            )


if __name__ == "__main__":
    unittest.main()
