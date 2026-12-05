"""Integration tests for Phase 67 HTTP endpoints: /api/sut-schema, /api/maintenance/prune, /api/alerts/policy."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "local-mini8"))
sys.path.insert(0, str(ROOT / "template"))

import console


class OpsPruneSchemaAndWebhookHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "tasks"
        self.bench = Path(self.tmp.name) / "bench"
        self.reports = Path(self.tmp.name) / "reports"
        self.sut = Path(self.tmp.name) / "sut"
        self.root.mkdir(parents=True)
        (self.bench / "cache").mkdir(parents=True)
        (self.bench / "env/venv/bin").mkdir(parents=True)
        (self.sut / "jiuwen_memory/api").mkdir(parents=True)
        self.reports.mkdir(parents=True)

        # Write static SUT schema file
        (self.sut / "config_schema.json").write_text(
            json.dumps({
                "schema_version": 1,
                "parameters": {
                    "retriever.default.params.boost_alpha": {
                        "type": "number",
                        "min": 0.0,
                        "max": 5.0,
                        "default": 1.0,
                    }
                },
            }),
            encoding="utf-8",
        )

        # Seed an old reported run dir with a valid 6-section report and a reclaimable heavy dir
        old_run = self.reports / "2020-01-01" / "agent_memory__baseline_top50"
        (old_run / "scores").mkdir(parents=True)
        (old_run / "scores" / "big.json").write_text("x" * 2048, encoding="utf-8")
        (old_run / "daily_eval_report.json").write_text(
            json.dumps({
                "schema_version": 1,
                "1_test_subject": {},
                "2_config_group": {},
                "3_question_results_and_accuracy": {},
                "4_question_token_usage_by_stage": {},
                "5_question_duration_by_stage": {},
                "6_cache_hit_rate_stats": {},
            }),
            encoding="utf-8",
        )
        (old_run / "daily_eval_report.md").write_text("# report", encoding="utf-8")
        (old_run / "daily_eval_report.html").write_text("<html></html>", encoding="utf-8")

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

    def test_sut_schema_dynamic_validation_prune_and_alert_policy_http(self):
        # 1. /api/sut-schema reads static file cleanly
        code, sc = self._req("GET", "/api/sut-schema")
        self.assertEqual(code, 200)
        self.assertEqual(sc["source"], "sut_file")
        self.assertEqual(sc["extra_parameter_count"], 1)

        # /api/canonical-profile/resolve enforces dynamic SUT schema bounds
        code, ok_res = self._req("POST", "/api/canonical-profile/resolve", {
            "base_preset": "baseline_top50",
            "overrides": {"retriever.default.params.boost_alpha": 2.5},
        })
        self.assertEqual(code, 200)
        code, bad_res = self._req("POST", "/api/canonical-profile/resolve", {
            "base_preset": "baseline_top50",
            "overrides": {"retriever.default.params.boost_alpha": 99.0},
        })
        self.assertEqual(code, 400)
        self.assertIn("超出数值范围", bad_res["error"])

        # 2. /api/maintenance/prune dry-run preserves files, apply reclaims scores/ while keeping reports!
        old_run = self.reports / "2020-01-01" / "agent_memory__baseline_top50"
        code, dry = self._req("POST", "/api/maintenance/prune", {"keep_days": 7, "apply": False, "skip_backend": True})
        self.assertEqual(code, 200)
        self.assertEqual(dry["mode"], "dry_run")
        self.assertTrue((old_run / "scores" / "big.json").is_file())

        code, applied = self._req("POST", "/api/maintenance/prune", {"keep_days": 7, "apply": True, "skip_backend": True})
        self.assertEqual(code, 200)
        self.assertEqual(applied["mode"], "apply")
        self.assertFalse((old_run / "scores").exists())
        self.assertTrue((old_run / "daily_eval_report.json").is_file())
        self.assertTrue((old_run / "daily_eval_report.html").is_file())

        # 3. /api/alerts/policy GET & POST
        code, pol = self._req("GET", "/api/alerts/policy")
        self.assertEqual(code, 200)
        self.assertFalse(pol["enabled"])

        code, saved = self._req("POST", "/api/alerts/policy", {
            "enabled": True,
            "webhook_url": "https://hooks.example.com/daily",
            "max_score_drop_pct": 2.0,
            "max_retrieval_p95_increase_pct": 20.0,
            "notify_on_judge_change": True,
        })
        self.assertEqual(code, 200)
        self.assertTrue(saved["enabled"])
        code, reloaded = self._req("GET", "/api/alerts/policy")
        self.assertEqual(reloaded["webhook_url"], "https://hooks.example.com/daily")


if __name__ == "__main__":
    unittest.main()
