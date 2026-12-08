"""Integration tests for Phase 66 HTTP endpoints: /api/eval-sets*, /api/launch/sweep-preview, and sweep launch."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "local-mini8"))
sys.path.insert(0, str(ROOT / "template"))

import console


class TargetedReevalAndSweepHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "tasks"
        self.bench = Path(self.tmp.name) / "bench"
        self.reports = Path(self.tmp.name) / "reports"
        self.sut = Path(self.tmp.name) / "sut"
        self.root.mkdir(parents=True)
        (self.bench / "cache").mkdir(parents=True)
        (self.bench / "env/venv/bin").mkdir(parents=True)
        (self.bench / "datasets/daily-v1").mkdir(parents=True)
        (self.sut / "jiuwen_memory/api").mkdir(parents=True)
        self.reports.mkdir(parents=True)
        (self.bench / "datasets/daily-v1/daily-v1-query-details.jsonl").write_text(
            "\n".join([
                json.dumps({"query_key": "longmemeval:q_alpha", "query": {
                    "query_id": "q_alpha", "history_id": "h1", "question": "Which city?",
                    "canonical_family": "knowledge_update", "evaluation": {"reference_answers": ["private"]},
                }}),
                json.dumps({"query_key": "longmemeval:conv#q2", "query": {
                    "query_id": "conv#q2", "history_id": "h1", "question": "Which day?",
                    "canonical_family": "temporal_reasoning",
                }}),
                json.dumps({"query_id": "q_gamma", "source_id": "beam", "history_id": "h2"}),
            ]) + "\n",
            encoding="utf-8",
        )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), console.Handler)
        self.server.task_root = self.root
        self.server.bench = self.bench
        self.server.sut = self.sut
        self.server.daily_reports = self.reports
        self.server.revision = "a" * 40
        self.server.tags = []
        self.server.credential = "test-cred"
        self.server.public_origin = None
        self.server.max_concurrent = 2
        self.server.explorer_mcp = ""
        self.server.allow_local_sut = True
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Origin": self.base}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_eval_set_preview_crud_and_1d_sweep_launch(self):
        # 1. Targeted query_ids preview counts unique histories accurately
        code, prev = self._req("POST", "/api/eval-sets/preview", {
            "query_ids": ["q_alpha", "conv#q2", "q_gamma", "q_missing"],
        })
        self.assertEqual(code, 200)
        self.assertTrue(prev["catalog_available"])
        self.assertEqual(prev["query_count"], 3)
        self.assertEqual(prev["history_count"], 2)
        self.assertEqual(prev["missing_ids"], ["q_missing"])

        code, catalog = self._req("GET", "/api/eval-sets/questions")
        self.assertEqual(code, 200)
        self.assertEqual([q["query_id"] for q in catalog["questions"]], ["q_alpha", "conv#q2", "q_gamma"])
        self.assertEqual(catalog["questions"][0], {
            "query_id": "q_alpha", "source_id": "longmemeval", "canonical_family": "knowledge_update",
            "question": "Which city?",
        })

        # 2. Save & fetch eval set
        code, created = self._req("POST", "/api/eval-sets", {
            "query_ids": ["q_alpha", "q_beta"],
            "label": "退化复测 2 题",
        })
        self.assertEqual(code, 201)
        code, fetched = self._req("GET", f"/api/eval-sets/{created['id']}")
        self.assertEqual(code, 200)
        self.assertEqual(fetched["query_ids"], ["q_alpha", "q_beta"])

        # 3. 1D sweep preview & launch expands single profile into suite batch
        code, sp_list = self._req("GET", "/api/system-profiles")
        self.assertEqual(code, 200)
        am_prof = next(p for p in sp_list["profiles"] if p["subject_id"] == "agent_memory")

        code, sw_prev = self._req("POST", "/api/launch/sweep-preview", {
            "profile_id": am_prof["id"],
            "param_key": "fuser.default.target",
            "values": ["weighted_rrf", "BM25_scored_fuser"],
        })
        self.assertEqual(code, 200)
        self.assertEqual(len(sw_prev["variants"]), 2)

        with mock.patch.object(
            console.daily_trigger,
            "launch_profile_suite",
            return_value={"batch_id": "2026-12-05_15-20-00", "targets": ["a", "b"]},
        ) as m_suite:
            code, launched = self._req("POST", "/api/launch", {
                "profile_ids": [am_prof["id"]],
                "model_profile_id": "default",
                "sample": {"kind": "targeted", "query_ids": ["q_alpha", "q_beta"]},
                "sweep": {"param_key": "cutoff", "values": [10, 20, 50]},
            })
        self.assertEqual(code, 202)
        self.assertEqual(launched["mode"], "suite")
        self.assertEqual(len(m_suite.call_args.kwargs["system_profiles"]), 3)


if __name__ == "__main__":
    unittest.main()
