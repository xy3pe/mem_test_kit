"""Unit tests for deterministic root-cause failure diagnosis and HTML/MD drill-down."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_report import (  # noqa: E402
    CutoffOutcome,
    HistoryInfo,
    QuestionInfo,
    SubjectRunData,
    build_daily_report,
    render_daily_report_html,
    render_daily_report_markdown,
)
from failure_diagnosis import (  # noqa: E402
    diagnose_question,
    extract_gold_events,
    extract_history_build_index,
    is_failed_or_imperfect,
    normalize_agent_memory_contexts,
    normalize_competitor_contexts,
    summarize_failure_diagnoses,
)


class FailureDiagnosisTests(unittest.TestCase):
    def test_all_failure_taxonomy_categories_are_classified_deterministically(
        self,
    ) -> None:
        history_doc = {
            "source_id": "locomo_refined",
            "history": {
                "history_id": "h1",
                "events": [
                    {
                        "event_id": "D1:1",
                        "session_id": "D1",
                        "timestamp": "2022-10-05T14:00:00",
                        "speaker": "Joanna",
                        "text": "I baked a chocolate raspberry tart today!",
                    },
                    {
                        "event_id": "D2:1",
                        "session_id": "D2",
                        "timestamp": "2022-10-10T10:00:00",
                        "speaker": "Joanna",
                        "text": "I always keep my stuffed dog Tilly with me while writing.",
                    },
                    {
                        "event_id": "D3:1",
                        "session_id": "D3",
                        "timestamp": "2022-10-12T10:00:00",
                        "speaker": "Joanna",
                        "text": "My sister Clara lives in Lisbon.",
                    },
                ],
            },
        }
        # History build has D1:1 and D2:1 persisted, but D3:1 dropped during extraction!
        build_doc = {
            "history_id": "h1",
            "key2ids": {"D1:1": ["u1"], "D2:1": ["u2"]},
            "persisted_units": [
                {
                    "id": "u1",
                    "segments": [
                        {
                            "content": "[Joanna]: I baked a chocolate raspberry tart today!"
                        }
                    ],
                    "temporal": {"t_message": "2022-10-05T14:00:00"},
                    "system_metadata": {"speaker": "Joanna", "session_id": "D1"},
                },
                {
                    "id": "u2",
                    "segments": [
                        {
                            "content": "[Joanna]: I always keep my stuffed dog Tilly with me while writing."
                        }
                    ],
                    "temporal": {"t_message": "2022-10-10T10:00:00"},
                    "system_metadata": {"speaker": "Joanna", "session_id": "D2"},
                },
            ],
        }
        hb_idx = extract_history_build_index(build_doc)

        # 1. metadata_loss: D1:1 is persisted & retrieved at rank 1, but content has NO date!
        gold_d1 = extract_gold_events(history_doc, ("D1:1",), ())
        ctxs_d1 = normalize_agent_memory_contexts(
            [
                {
                    "unit_id": "u1",
                    "score": 0.9,
                    "content": "[Joanna]: I baked a chocolate raspberry tart today!",
                }
            ],
            events_by_item=[["D1:1"]],
            sessions_by_item=[["D1"]],
            units_by_id=hb_idx["units_by_id"],
        )
        ev1, diag1, compact1 = diagnose_question(
            status="succeeded",
            passed=False,
            score=0.0,
            error=None,
            top_k=50,
            canonical_family="temporal_reasoning",
            raw_family="temporal",
            question="When did Joanna bake a chocolate raspberry tart?",
            reference_answers=("5 October, 2022",),
            model_answer="Not enough date info to determine.",
            gold_events=gold_d1,
            retrieved_contexts=ctxs_d1,
            history_build_index=hb_idx,
        )
        self.assertEqual(diag1["code"], "metadata_loss")
        self.assertEqual(ev1["first_gold_rank"], 1)
        self.assertIs(ev1["gold_content_has_date"], False)
        self.assertTrue(compact1[0]["is_gold"])
        self.assertEqual(compact1[0]["timestamp"], "2022-10-05T14:00:00")

        # 2. retrieval_miss: D2:1 is persisted, NOT in retrieved contexts
        gold_d2 = extract_gold_events(history_doc, ("D2:1",), ())
        ev2, diag2, _ = diagnose_question(
            status="succeeded",
            passed=False,
            score=0.0,
            error=None,
            top_k=50,
            canonical_family="single_fact_recall",
            raw_family="single",
            question="What does Joanna keep with her while writing?",
            reference_answers=("stuffed dog Tilly",),
            model_answer="Her journal.",
            gold_events=gold_d2,
            retrieved_contexts=ctxs_d1,
            history_build_index=hb_idx,
        )
        self.assertEqual(diag2["code"], "retrieval_miss")
        self.assertEqual(ev2["persisted_hits"], 1)
        self.assertEqual(ev2["retrieved_hits"], 0)

        # 3. extraction_loss: D3:1 was NOT persisted into store at all
        gold_d3 = extract_gold_events(history_doc, ("D3:1",), ())
        ev3, diag3, _ = diagnose_question(
            status="succeeded",
            passed=False,
            score=0.0,
            error=None,
            top_k=50,
            canonical_family="single_fact_recall",
            raw_family="single",
            question="Where does Clara live?",
            reference_answers=("Lisbon",),
            model_answer="Unknown.",
            gold_events=gold_d3,
            retrieved_contexts=ctxs_d1,
            history_build_index=hb_idx,
        )
        self.assertEqual(diag3["code"], "extraction_loss")
        self.assertEqual(ev3["persisted_hits"], 0)

        # 4. partial_retrieval: needs D1:1 + D2:1, only D1:1 retrieved
        gold_both = extract_gold_events(history_doc, ("D1:1", "D2:1"), ())
        ev4, diag4, _ = diagnose_question(
            status="succeeded",
            passed=False,
            score=0.0,
            error=None,
            top_k=50,
            canonical_family="multi_fact_synthesis",
            raw_family="multi",
            question="Combine tart and Tilly.",
            reference_answers=("tart and Tilly",),
            model_answer="Only tart.",
            gold_events=gold_both,
            retrieved_contexts=ctxs_d1,
            history_build_index=hb_idx,
        )
        self.assertEqual(diag4["code"], "partial_retrieval")
        self.assertAlmostEqual(ev4["evidence_recall_at_k"], 0.5)

        # 5. answer_reasoning_error: competitor hit HAS timestamp + gold text, still wrong
        comp_ctxs = normalize_competitor_contexts(
            [
                {
                    "id": "hit-1",
                    "score": 0.42,
                    "created_at": "2022-10-05T14:00:00+00:00",
                    "content": "[2022-10-05 14:00] user: [Joanna]: I baked a chocolate raspberry tart today!",
                }
            ]
        )
        ev5, diag5, _ = diagnose_question(
            status="succeeded",
            passed=False,
            score=0.0,
            error=None,
            top_k=50,
            canonical_family="temporal_reasoning",
            raw_family="temporal",
            question="When did Joanna bake a chocolate raspberry tart?",
            reference_answers=("5 October, 2022",),
            model_answer="November 2022.",
            gold_events=gold_d1,
            retrieved_contexts=comp_ctxs,
        )
        self.assertEqual(diag5["code"], "answer_reasoning_error")
        self.assertEqual(ev5["first_gold_rank"], 1)
        self.assertIs(ev5["gold_content_has_date"], True)

        # 6. judge_error_suspect: model answer contains reference verbatim, yet judge failed
        _, diag6, _ = diagnose_question(
            status="succeeded",
            passed=False,
            score=0.0,
            error=None,
            top_k=50,
            canonical_family="temporal_reasoning",
            raw_family="temporal",
            question="When did Joanna bake a chocolate raspberry tart?",
            reference_answers=("5 October, 2022",),
            model_answer="She made it on 5 October, 2022.",
            gold_events=gold_d1,
            retrieved_contexts=comp_ctxs,
        )
        self.assertEqual(diag6["code"], "judge_error_suspect")

        # 7. runtime_error
        _, diag7, _ = diagnose_question(
            status="failed",
            passed=None,
            score=None,
            error="TimeoutError: exceeded 120s",
            top_k=50,
            canonical_family="single_fact_recall",
            raw_family="single",
            question="Test?",
            reference_answers=("yes",),
            model_answer="",
            gold_events=gold_d1,
            retrieved_contexts=(),
        )
        self.assertEqual(diag7["code"], "runtime_error")

        summary = summarize_failure_diagnoses(
            [
                {
                    "query_id": "q1",
                    "top_k": 50,
                    "is_primary_cutoff": True,
                    "diagnosis": diag1,
                    "evidence_check": ev1,
                },
                {
                    "query_id": "q2",
                    "top_k": 50,
                    "is_primary_cutoff": True,
                    "diagnosis": diag2,
                    "evidence_check": ev2,
                },
            ],
            primary_cutoff=50,
        )
        self.assertEqual(summary["failed_or_imperfect_count"], 2)
        self.assertEqual(summary["evidence_recall_at_k_percent"], 50.0)

    def test_report_renders_diagnosis_summary_and_collapsible_details(self) -> None:
        gold = (
            {
                "kind": "event",
                "event_id": "D1:1",
                "session_id": "D1",
                "timestamp": "2022-10-05T14:00:00",
                "speaker": "Joanna",
                "text": "I baked a chocolate raspberry tart today!",
            },
        )
        data = SubjectRunData(
            subject={
                "subject_id": "agent_memory",
                "subject_name": "Agent Memory",
                "subject_type": "agent_memory",
                "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                "commit": "abc123",
                "kit_commit": "def456",
            },
            config_group={
                "name": "infer_false_keyword_top50",
                "description": "test",
                "cutoffs": [50],
                "primary_cutoff": 50,
            },
            selection={"selection_key": "daily-v1", "selection_digest": "d1"},
            run_id="r1",
            run_date="2026-12-01",
            started_at="2026-12-01T09:00:00+08:00",
            finished_at="2026-12-01T09:01:00+08:00",
            total_wall_seconds=60.0,
            cutoffs=(50,),
            primary_cutoff=50,
            histories=(
                HistoryInfo(
                    history_id="h1",
                    source_id="locomo_refined",
                    event_count=5,
                    build_seconds=3.0,
                    status="succeeded",
                ),
            ),
            questions=(
                QuestionInfo(
                    query_id="q0034",
                    source_id="locomo_refined",
                    history_id="h1",
                    canonical_family="temporal_reasoning",
                    raw_family="temporal",
                    question="When did Joanna make a chocolate tart?",
                    question_time="2022-12-01",
                    reference_answers=("5 October, 2022",),
                    evidence_event_ids=("D1:1",),
                    gold_events=gold,
                ),
            ),
            outcomes=(
                CutoffOutcome(
                    query_id="q0034",
                    source_id="locomo_refined",
                    history_id="h1",
                    top_k=50,
                    status="succeeded",
                    metric_name="locomo_accuracy",
                    score=0.0,
                    passed=False,
                    actual_k=1,
                    model_answer="Cannot determine date.",
                    judge_rationale="WRONG",
                    retrieved_contexts=(
                        {
                            "rank": 1,
                            "unit_id": "u1",
                            "score": 0.91,
                            "timestamp": "2022-10-05T14:00:00",
                            "event_ids": ["D1:1"],
                            "session_ids": ["D1"],
                            "content": "[Joanna]: I baked a chocolate raspberry tart today!",
                        },
                    ),
                ),
            ),
            events=(),
        )
        report = build_daily_report(data, generated_at="2026-12-01T09:02:00+08:00")
        q_row = report["3_question_results_and_accuracy"]["questions"][0]
        self.assertEqual(q_row["diagnosis"]["code"], "metadata_loss")

        md = render_daily_report_markdown(report)
        html = render_daily_report_html(report)
        for expected in (
            "错题根因分布",
            "召回缺时间/元信息",
            "When did Joanna make a chocolate tart?",
            "5 October, 2022",
            "Cannot determine date.",
            "<details",
            "会话起始时间",
        ):
            self.assertIn(expected, md)
            self.assertIn(expected, html)
        self.assertIn('id="q-1"', md)
        self.assertIn("[召回缺时间/元信息](#q-1)", md)
        self.assertIn('id="diag-row-1"', html)
        self.assertIn('id="q-toolbar"', html)

    def test_setup_sh_copies_all_local_imported_modules(self) -> None:
        import ast

        setup_text = (MINI8_DIR / "setup.sh").read_text(encoding="utf-8")
        local_py = {p.stem for p in MINI8_DIR.glob("*.py")}
        entry_files = [
            MINI8_DIR / "daily_runner.py",
            MINI8_DIR / "daily_report.py",
            MINI8_DIR / "daily_summary.py",
            MINI8_DIR / "failure_diagnosis.py",
            MINI8_DIR / "daily_query.py",
            MINI8_DIR / "run.py",
            MINI8_DIR / "competitors" / "score.py",
            MINI8_DIR / "competitors" / "memory_run.py",
        ]
        imported_local: set[str] = set()
        for path in entry_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root in local_py:
                            imported_local.add(root)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root = node.module.split(".")[0]
                    if root in local_py:
                        imported_local.add(root)
        self.assertIn("failure_diagnosis", imported_local)
        for mod in sorted(imported_local):
            self.assertIn(f"{mod}.py", setup_text)

    def test_provenance_merge_chain_and_cycle_guard(self) -> None:
        build_doc = {
            "history_id": "h1",
            "key2ids": {"D1:1": ["u_old"], "D2:1": ["u_cyc_a"]},
            "persisted_units": [
                {
                    "id": "u_new",
                    "provenance": ["u_old"],
                    "source_ref": "",
                    "segments": [{"content": "Merged memory for D1:1"}],
                    "temporal": {"t_event": "2022-10-05T14:00:00"},
                    "system_metadata": {"speaker": "Joanna", "session_id": "D1"},
                },
                {
                    "id": "u_cyc_a",
                    "provenance": ["u_cyc_b"],
                    "segments": [{"content": "Cycle node A"}],
                },
                {
                    "id": "u_cyc_b",
                    "source_ref": "u_cyc_a",
                    "segments": [{"content": "Cycle node B"}],
                },
            ],
        }
        idx = extract_history_build_index(build_doc)
        self.assertIn("D1:1", idx["units_by_event"])
        self.assertEqual(idx["units_by_event"]["D1:1"][0]["unit_id"], "u_new")
        self.assertIn("D2:1", idx["units_by_event"])

        # D1:1 is persisted via merged u_new, NOT extraction_loss when unretrieved
        gold = (
            {
                "kind": "event",
                "event_id": "D1:1",
                "session_id": "D1",
                "timestamp": "2022-10-05T14:00:00",
                "text": "Original D1:1 text",
            },
        )
        ev, diag, _ = diagnose_question(
            status="succeeded",
            passed=False,
            score=0.0,
            error=None,
            top_k=50,
            canonical_family="single_fact_recall",
            raw_family="single",
            question="Test?",
            reference_answers=("ans",),
            model_answer="wrong",
            gold_events=gold,
            retrieved_contexts=(),
            history_build_index=idx,
        )
        self.assertEqual(ev["persisted_hits"], 1)
        self.assertEqual(diag["code"], "retrieval_miss")

    def test_edge_cases_ranks_nan_session_turns_and_word_boundary(self) -> None:
        # Malformed history_doc must not crash
        self.assertEqual(
            extract_gold_events({"history": "bad"}, ("D1:1",), ())[0]["text"], ""
        )

        # Session with >3 turns: gold turn is at turn #6
        sess_history = {
            "history": {
                "events": [
                    {
                        "event_id": f"S1:{i}",
                        "session_id": "S1",
                        "timestamp": "2023-05-01T10:00:00",
                        "speaker": "User",
                        "content": f"Filler conversation turn number {i} about weather.",
                    }
                    for i in range(1, 6)
                ]
                + [
                    {
                        "event_id": "S1:6",
                        "session_id": "S1",
                        "timestamp": "2023-05-01T10:05:00",
                        "speaker": "User",
                        "content": "My favorite jazz saxophonist is John Coltrane from North Carolina.",
                    }
                ]
            }
        }
        sess_gold = extract_gold_events(sess_history, (), ("S1",))
        ev_sess, diag_sess, _ = diagnose_question(
            status="succeeded",
            passed=False,
            score=float("nan"),
            error=None,
            top_k=50,
            canonical_family="single_fact_recall",
            raw_family="single",
            question="Who is the favorite saxophonist?",
            reference_answers=("male",),
            model_answer="The speaker is female and likes Miles Davis.",
            gold_events=sess_gold,
            retrieved_contexts=[
                "not-a-dict",  # type: ignore[list-item]
                {
                    "rank": "bad-rank",
                    "event_ids": "S1:1",
                    "content": "Unrelated chunk.",
                },
                {
                    "rank": False,
                    "content": "My favorite jazz saxophonist is John Coltrane from North Carolina.",
                },
            ],
        )
        # Session turn #6 matched at normalized rank 2 (index 2 of valid mappings, wait: 1-based enumerate index 3)
        self.assertEqual(ev_sess["retrieved_hits"], 1)
        # "male" must NOT match "female" as judge_error_suspect
        self.assertEqual(diag_sess["code"], "answer_reasoning_error")

    def test_markdown_xss_escape_dynamic_fence_and_rank_gt12_gold_preserved(
        self,
    ) -> None:
        gold = (
            {
                "kind": "event",
                "event_id": "D9:1",
                "session_id": "D9",
                "timestamp": "2022-10-05T14:00:00",
                "text": "Gold fact",
            },
        )
        ctxs = [
            {
                "rank": i,
                "unit_id": f"u{i}",
                "score": round(1.0 / i, 4),
                "timestamp": "2022-10-05T14:00:00",
                "event_ids": ["D9:1"] if i == 25 else [f"D1:{i}"],
                "session_ids": ["D9"] if i == 25 else ["D1"],
                "content": f"Context line {i}",
            }
            for i in range(1, 26)
        ]
        data = SubjectRunData(
            subject={
                "subject_id": "agent_memory",
                "subject_name": "Agent Memory",
                "subject_type": "agent_memory",
                "repository": "",
                "commit": "abc",
                "kit_commit": "def",
            },
            config_group={
                "name": "cfg",
                "description": "d",
                "cutoffs": [50],
                "primary_cutoff": 50,
            },
            selection={"selection_key": "daily-v1", "selection_digest": "d1"},
            run_id="r1",
            run_date="2026-12-01",
            started_at="2026-12-01T09:00:00+08:00",
            finished_at="2026-12-01T09:01:00+08:00",
            total_wall_seconds=10.0,
            cutoffs=(50,),
            primary_cutoff=50,
            histories=(
                HistoryInfo(
                    history_id="h1",
                    source_id="longmemeval",
                    event_count=25,
                    build_seconds=1.0,
                    status="succeeded",
                ),
            ),
            questions=(
                QuestionInfo(
                    query_id="q<script>1",
                    source_id="longmemeval",
                    history_id="h1",
                    canonical_family="single_fact_recall",
                    question="Test </summary><script>alert(1)</script>?",
                    reference_answers=("gold",),
                    evidence_event_ids=("D9:1",),
                    gold_events=gold,
                ),
            ),
            outcomes=(
                CutoffOutcome(
                    query_id="q<script>1",
                    source_id="longmemeval",
                    history_id="h1",
                    top_k=50,
                    status="succeeded",
                    metric_name="longmemeval_accuracy",
                    score=0.0,
                    passed=False,
                    actual_k=25,
                    model_answer="## Step 1\n```python\nprint(1)\n```\nANSWER: wrong answer",
                    judge_rationale="WRONG",
                    retrieved_contexts=tuple(ctxs),
                ),
            ),
            events=(),
        )
        report = build_daily_report(data, generated_at="2026-12-01T09:02:00+08:00")
        md = render_daily_report_markdown(report)
        # Raw script/closing summary tag must be escaped inside <summary>
        self.assertNotIn("</summary><script>", md)
        self.assertIn("&lt;/summary&gt;&lt;script&gt;", md)
        # Dynamic 4-backtick fence wraps embedded ``` block
        self.assertIn("````text", md)
        # Final ANSWER extracted cleanly
        self.assertIn("模型最终答案**：wrong answer", md)
        # Rank-25 gold hit must be preserved in Markdown table & heading count matches (12 + 1 = 13)
        self.assertIn("展示 13 条", md)
        self.assertIn("Context line 25", md)

    def test_competitor_collect_prefers_full_evidence_hits_over_truncated_result_contexts(
        self,
    ) -> None:
        import json
        import tempfile
        from daily_report import collect_competitor_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = root / "frozen"
            comp = root / "comp"
            (frozen / "artifacts" / "canonical" / "histories").mkdir(parents=True)
            (frozen / "artifacts" / "canonical" / "queries").mkdir(parents=True)
            (comp / "scores" / "q1" / "50").mkdir(parents=True)

            gold_sentence = (
                "I always keep my stuffed animal dog named Tilly with me while writing."
            )
            (frozen / "artifacts" / "canonical" / "histories" / "h1.json").write_text(
                json.dumps(
                    {
                        "source_id": "locomo_refined",
                        "history": {
                            "history_id": "h1",
                            "events": [
                                {
                                    "event_id": "D24:4",
                                    "session_id": "D24",
                                    "timestamp": "2022-10-21T14:01:00",
                                    "content": f"[Joanna]: {gold_sentence}",
                                }
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )
            (frozen / "artifacts" / "canonical" / "queries" / "q1.json").write_text(
                json.dumps(
                    {
                        "source_id": "locomo_refined",
                        "query": {
                            "query_id": "q1",
                            "history_id": "h1",
                            "canonical_family": "single_fact_recall",
                            "raw_family": "single",
                            "question": "What does Joanna keep while writing?",
                            "evidence_event_ids": ["D24:4"],
                            "evaluation": {
                                "reference_answers": ["stuffed animal dog named Tilly"]
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Full chunk in evidence-*.json has gold evidence AFTER char 600!
            long_chunk = ("Filler sentence about turtles. " * 25) + gold_sentence
            (comp / "run-spec.json").write_text(
                json.dumps(
                    {
                        "run_date": "2026-12-01",
                        "frozen_dir": str(frozen),
                        "subject": {
                            "subject_id": "mnemotree",
                            "subject_name": "mnemotree",
                            "subject_type": "competitor",
                        },
                        "config_group": {
                            "name": "mnemotree_default_top50",
                            "cutoffs": [50],
                            "primary_cutoff": 50,
                        },
                    }
                ),
                encoding="utf-8",
            )
            (comp / "evidence-q1.json").write_text(
                json.dumps(
                    {
                        "source": "locomo_refined",
                        "history": "h1",
                        "query": "q1",
                        "status": "complete",
                        "hits": [
                            {
                                "id": "chunk-1",
                                "score": 0.88,
                                "created_at": "2022-10-21T14:01:00+00:00",
                                "content": long_chunk,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            # result.json stores a 450-char truncated retrieved_contexts (which drops gold_sentence!)
            (comp / "scores" / "q1" / "50" / "result.json").write_text(
                json.dumps(
                    {
                        "source": "locomo_refined",
                        "history": "h1",
                        "query": "q1",
                        "depth": 50,
                        "status": "succeeded",
                        "actual_k": 1,
                        "answer": "Wrong answer",
                        "judge": {
                            "passed": False,
                            "primary_metric_name": "locomo_accuracy",
                            "primary_metric_value": 0.0,
                            "rationale": "WRONG",
                        },
                        "retrieved_contexts": [
                            {
                                "rank": 1,
                                "unit_id": "chunk-1",
                                "score": 0.88,
                                "timestamp": "2022-10-21T14:01:00+00:00",
                                "content": long_chunk[:450],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            data = collect_competitor_run(comp, frozen_dir=frozen)
            rep = build_daily_report(data, generated_at="2026-12-01T10:00:00+08:00")
            q_row = rep["3_question_results_and_accuracy"]["questions"][0]
            # Must use full chunk from evidence-q1.json -> gold HIT at rank 1, NOT retrieval_miss!
            self.assertEqual(q_row["evidence_check"]["retrieved_hits"], 1)
            self.assertEqual(q_row["evidence_check"]["first_gold_rank"], 1)
            self.assertEqual(q_row["diagnosis"]["code"], "answer_reasoning_error")

    def test_extract_final_answer_picks_last_label_and_inf_and_safe_js(self) -> None:
        from daily_report import _extract_final_answer as report_extract
        from daily_summary import _extract_final_answer as summary_extract

        draft_then_final = (
            "Answer: maybe 2021\n"
            "Wait, re-checking the memory timestamps carefully...\n"
            "Final Answer: March 2022"
        )
        for fn in (report_extract, summary_extract):
            ans, has_cot = fn(draft_then_final)
            self.assertEqual(ans, "March 2022")
            self.assertTrue(has_cot)

            short_direct, short_cot = fn("Answer: Yes")
            self.assertEqual(short_direct, "Yes")
            self.assertFalse(short_cot)

        # ±inf context scores are sanitized to None, and ±inf question scores are imperfect
        ctxs = normalize_competitor_contexts(
            [{"rank": 1, "score": float("inf"), "content": "hello"}]
        )
        self.assertIsNone(ctxs[0]["score"])
        self.assertTrue(
            is_failed_or_imperfect(status="succeeded", passed=None, score=float("inf"))
        )
        self.assertTrue(
            is_failed_or_imperfect(status="succeeded", passed=None, score=float("-inf"))
        )

        # Rendered HTML must avoid querySelector string concatenation for data-filter-diag
        # and escape numeric/external fields like retrieved_rank.
        rep = build_daily_report(
            SubjectRunData(
                subject={
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "subject_type": "agent_memory",
                    "repository": "",
                    "commit": "abc123",
                    "kit_commit": "def456",
                },
                config_group={
                    "name": "baseline_top50",
                    "description": "test",
                    "cutoffs": [50],
                    "primary_cutoff": 50,
                },
                selection={"selection_key": "daily-v1", "selection_digest": "d1"},
                run_id="r1",
                run_date="2026-12-01",
                started_at="2026-12-01T09:00:00+08:00",
                finished_at="2026-12-01T09:01:00+08:00",
                total_wall_seconds=10.0,
                cutoffs=(50,),
                primary_cutoff=50,
                histories=(
                    HistoryInfo(
                        history_id="h1",
                        source_id="locomo_refined",
                        event_count=1,
                        build_seconds=1.0,
                        status="succeeded",
                    ),
                ),
                questions=(
                    QuestionInfo(
                        query_id="q1",
                        source_id="locomo_refined",
                        history_id="h1",
                        canonical_family="single_fact_recall",
                        raw_family="single",
                        question="When did I start hiking?",
                        question_time="2022-06-01",
                        reference_answers=("May 2022",),
                        evidence_event_ids=("ev-1",),
                        gold_events=(
                            {
                                "kind": "event",
                                "event_id": "ev-1",
                                "timestamp": "2022-05-01",
                                "text": "I started hiking in May 2022.",
                            },
                        ),
                    ),
                ),
                outcomes=(
                    CutoffOutcome(
                        query_id="q1",
                        source_id="locomo_refined",
                        history_id="h1",
                        top_k=50,
                        status="succeeded",
                        metric_name="locomo_accuracy",
                        score=0.0,
                        passed=False,
                        actual_k=1,
                        model_answer="Wrong",
                        retrieved_contexts=(
                            {
                                "rank": 1,
                                "unit_id": "u1",
                                "score": 0.9,
                                "timestamp": "2022-05-01",
                                "event_ids": ["ev-1"],
                                "content": "I started hiking in May 2022.",
                            },
                        ),
                    ),
                ),
                events=(),
            )
        )
        rep["3_question_results_and_accuracy"]["questions"][0]["evidence_check"][
            "gold_items"
        ][0]["retrieved_rank"] = "<img src=x>"
        html = render_daily_report_html(rep)
        self.assertNotIn("data-filter-diag=\"' + code", html)
        self.assertIn("getAttribute('data-filter-diag') === code", html)
        self.assertNotIn("<img src=x>", html)
        self.assertIn("&lt;img src=x&gt;", html)
        # No row has an error -> 错误 column is omitted cleanly; kv-table & wide-table applied
        self.assertNotIn("<th>错误</th>", html)
        self.assertIn('<table class="kv-table">', html)

        # Embedding digest formatting preserves short version names like jina-embeddings-v3
        from daily_report import _fmt_embed_digest

        self.assertEqual(_fmt_embed_digest("jina-embeddings-v3"), "jina-embeddings-v3")
        self.assertEqual(_fmt_embed_digest("a" * 64), "a" * 16)

        # Identical gold text vs persisted snippet deduplicates in HTML & MD, and **bold** renders safely
        rep["3_question_results_and_accuracy"]["questions"][0]["model_answer"] = (
            "Final Answer: **May 2022** <b>raw</b>"
        )
        rep["3_question_results_and_accuracy"]["questions"][0]["evidence_check"][
            "gold_items"
        ][0]["persisted_snippets"] = [
            {"timestamp": "2022-05-01", "content": "I started hiking in May 2022."}
        ]
        html2 = render_daily_report_html(rep)
        md2 = render_daily_report_markdown(rep)
        self.assertIn("落库记忆与原始对话一致", html2)
        self.assertIn("与原始对话一致", md2)
        self.assertIn("<strong>May 2022</strong>", html2)
        self.assertIn("&lt;b&gt;raw&lt;/b&gt;", html2)


if __name__ == "__main__":
    unittest.main()
