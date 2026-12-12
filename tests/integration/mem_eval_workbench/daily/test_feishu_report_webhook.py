"""Integration tests for scheduled daily report delivery to Feishu webhooks."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from mem_eval_workbench.daily import feishu_report_webhook as feishu


class FeishuReportWebhookTests(unittest.TestCase):
    """Verify scheduled daily completion event filtering, formatting, and multi-bot fanout."""

    batch = "2026-12-10_00-00-19"
    event = {"event": "daily_evaluation_completed", "run_date": batch, "status": "failed"}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reports = Path(tmp.name)
        self.directory = reports / self.batch
        self.suite = self.directory / ".console-suite" / "suite.json"
        self.suite.parent.mkdir(parents=True)
        self.suite.write_text('{"trigger_source": "daily_schedule"}', encoding="utf-8")
        (self.directory / "daily-summary.html").touch()
        server = feishu.ReportServer(("127.0.0.1", 0), feishu.ReportHandler)
        self.server = server
        server.webhook = feishu.ReportWebhook(
            reports,
            "https://console.example/eval/",
            "https://open.feishu.cn/open-apis/bot/v2/hook/test",
        )
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.address = server.server_address
        mock_http = patch.object(feishu, "urlopen")
        self.send = mock_http.start()
        self.addCleanup(mock_http.stop)

    def post(self, event: dict[str, object]) -> int:
        host, port = self.address[:2]
        conn = HTTPConnection(str(host), int(port), timeout=2)
        try:
            conn.request(
                "POST",
                "/daily-report",
                json.dumps(event),
                {"Content-Type": "application/json"},
            )
            return conn.getresponse().status
        finally:
            conn.close()

    def test_forwards_archived_scheduled_report(self) -> None:
        commit = "1234567890abcdef" * 2 + "12345678"
        detail = self.directory / "baseline" / "daily_eval_report.json"
        detail.parent.mkdir()
        detail.write_text(
            json.dumps(
                {
                    "1_test_subject": {
                        "subject_id": "agent_memory",
                        "commit": commit,
                        "kit_commit": "deadbeef",
                    }
                }
            ),
            encoding="utf-8",
        )
        overview = [
            {"subject_id": "agent_memory", "is_baseline": False, "overall_mean_score_percent": 99},
            {
                "subject_id": "agent_memory",
                "is_baseline": True,
                "overall_mean_score_percent": 58.68,
                "binary_accuracy_percent": 80,
                "commit": commit[:12],
                "report_json": "baseline/daily_eval_report.json",
            },
        ]
        (self.directory / "daily-summary.json").write_text(
            json.dumps({"selection_groups": [{"1_overview": overview}]}),
            encoding="utf-8",
        )
        self.send.return_value = io.BytesIO(b'{"code":0}')
        self.assertEqual(self.post(self.event), 204)
        self.send.assert_called_once()
        request = self.send.call_args.args[0]
        self.assertEqual(request.full_url, "https://open.feishu.cn/open-apis/bot/v2/hook/test")
        payload = json.loads(request.data)
        self.assertEqual(payload["msg_type"], "post")
        link = f"https://console.example/eval/daily-reports/{self.batch}/daily-summary.html"
        self.assertEqual(
            payload["content"]["post"]["zh_cn"],
            {
                "title": "agent memory评测日报 · 2026-12-10",
                "content": [
                    [{"tag": "text", "text": f"commitid：{commit}"}],
                    [{"tag": "text", "text": "任务状态：失败"}],
                    [{"tag": "text", "text": "正确率：58.68%"}],
                    [
                        {"tag": "text", "text": "报告链接："},
                        {"tag": "a", "text": link, "href": link},
                    ],
                ],
            },
        )

    def test_multiple_and_unavailable_baselines(self) -> None:
        self.assertEqual(feishu.baseline_fields(self.directory), ("暂无", "暂无"))
        row = {"subject_id": "agent_memory", "is_baseline": True, "commit": "123456abcdef"}
        groups = [
            {"selection_key": "A", "1_overview": [row | {"overall_mean_score_percent": 0}]},
            {"selection_key": "B", "1_overview": [row]},
        ]
        (self.directory / "daily-summary.json").write_text(
            json.dumps({"selection_groups": groups}),
            encoding="utf-8",
        )
        self.assertEqual(
            feishu.baseline_fields(self.directory),
            ("A 123456abcdef / B 123456abcdef", "A 0.00% / B 暂无"),
        )

    def test_each_distinct_bot_gets_same_report_even_on_partial_failure(self) -> None:
        first = "https://open.feishu.cn/open-apis/bot/v2/hook/first"
        second = "https://open.feishu.cn/open-apis/bot/v2/hook/second"
        self.server.webhook = feishu.ReportWebhook(
            self.directory.parent,
            "https://console.example",
            f"{first}\n{second}\n\n{first}\n",
        )
        for rejected, expected in ((None, 204), (first, 502)):
            with self.subTest(rejected=rejected):
                self.send.reset_mock()

                def _fake_send(request, timeout, *, bad=rejected):
                    _ = timeout
                    return io.BytesIO(
                        b'{"code":19024}' if request.full_url == bad else b'{"code":0}'
                    )

                self.send.side_effect = _fake_send
                self.assertEqual(self.post(self.event), expected)
                calls = [call.args[0] for call in self.send.call_args_list]
                self.assertCountEqual([req.full_url for req in calls], [first, second])
                self.assertEqual(calls[0].data, calls[1].data)

    def test_only_scheduled_completion_after_summary_exists(self) -> None:
        self.assertEqual(self.post({"event": "daily_update_degraded"}), 204)
        self.assertEqual(self.post(self.event | {"run_date": "../unrelated"}), 400)
        (self.directory / "daily-summary.html").unlink()
        self.assertEqual(self.post(self.event), 503)
        for source in ("daily_manual", "profile_suite"):
            self.suite.write_text(json.dumps({"trigger_source": source}), encoding="utf-8")
            self.assertEqual(self.post(self.event), 204)
        self.suite.unlink()
        self.assertEqual(self.post(self.event), 204)
        self.send.assert_not_called()

    def test_manual_weekly_and_unknown_origins_do_not_notify(self) -> None:
        weekly = {"routine_plan": "weekly_locomo", "trigger": "manual"}
        for meta in ({}, {"trigger_source": "daily"}, weekly, {"trigger": "schedule"}):
            self.suite.write_text(json.dumps(meta))
            self.assertEqual(self.post(self.event), 204)
        self.send.assert_not_called()
        self.suite.write_text(json.dumps(weekly | {"trigger": "schedule"}))
        self.send.return_value = io.BytesIO(b'{"code":0}')
        self.assertEqual(self.post(self.event), 204)
        post = json.loads(self.send.call_args.args[0].data)["content"]["post"]["zh_cn"]
        self.assertIn("LoCoMo 周评", post["title"])

    def test_rejected_or_invalid_receipt_is_not_success(self) -> None:
        for receipt in (b'{"code":19024}', b'{"code":false}', b"{}", b"not JSON"):
            with self.subTest(receipt=receipt):
                self.send.return_value = io.BytesIO(receipt)
                self.assertEqual(self.post(self.event), 502)
        self.send.side_effect = OSError("private-test-token")
        with self.assertLogs(level="WARNING") as log:
            self.assertEqual(self.post(self.event), 502)
        self.assertNotIn("private-test-token", str(log.output))


if __name__ == "__main__":
    unittest.main()
