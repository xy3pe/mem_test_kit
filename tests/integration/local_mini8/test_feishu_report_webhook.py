import io
import json
import sys
import tempfile
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "template"))
from evaluation.control import feishu_report_webhook as feishu


class FeishuReportWebhookTests(unittest.TestCase):
    batch = "2026-12-10_00-00-19"
    event = {"event": "daily_evaluation_completed", "run_date": batch, "status": "failed"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reports = Path(tmp.name)
        self.directory = reports / self.batch
        self.suite = self.directory / ".console-suite" / "suite.json"
        self.suite.parent.mkdir(parents=True)
        self.suite.write_text('{"trigger_source": "daily_schedule"}')
        (self.directory / "daily-summary.html").touch()
        server = ThreadingHTTPServer(("127.0.0.1", 0), feishu.ReportHandler)
        server.webhook = feishu.ReportWebhook(reports, "https://console.example/eval/",
                                              "https://open.feishu.cn/open-apis/bot/v2/hook/test")
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.address = server.server_address
        mock_http = patch.object(feishu, "urlopen")
        self.send = mock_http.start()
        self.addCleanup(mock_http.stop)

    def post(self, event):
        conn = HTTPConnection(*self.address, timeout=2)
        try:
            conn.request("POST", "/daily-report", json.dumps(event), {"Content-Type": "application/json"})
            return conn.getresponse().status
        finally:
            conn.close()

    def test_forwards_archived_scheduled_report(self):
        self.send.return_value = io.BytesIO(b'{"code":0}')
        self.assertEqual(self.post(self.event), 204)
        self.send.assert_called_once()
        request = self.send.call_args.args[0]
        self.assertEqual(request.full_url, "https://open.feishu.cn/open-apis/bot/v2/hook/test")
        payload = json.loads(request.data)
        self.assertEqual(payload["msg_type"], "text")
        self.assertIn("评测状态：失败", payload["content"]["text"])
        self.assertIn(f"https://console.example/eval/daily-reports/{self.batch}/daily-summary.html",
                      payload["content"]["text"])

    def test_only_scheduled_completion_after_summary_exists(self):
        self.assertEqual(self.post({"event": "daily_update_degraded"}), 204)
        self.assertEqual(self.post(self.event | {"run_date": "../unrelated"}), 400)
        (self.directory / "daily-summary.html").unlink()
        self.assertEqual(self.post(self.event), 503)
        for source in ("daily_manual", "profile_suite"):
            self.suite.write_text(json.dumps({"trigger_source": source}))
            self.assertEqual(self.post(self.event), 204)
        self.suite.unlink()
        self.assertEqual(self.post(self.event), 204)
        self.send.assert_not_called()

    def test_rejected_or_invalid_receipt_is_not_success(self):
        for receipt in (b'{"code":19024}', b'{"code":false}', b'{}', b'not JSON'):
            with self.subTest(receipt=receipt):
                self.send.return_value = io.BytesIO(receipt)
                self.assertEqual(self.post(self.event), 502)
        self.send.side_effect = OSError("private-test-token")
        with self.assertLogs(level="WARNING") as log:
            self.assertEqual(self.post(self.event), 502)
        self.assertNotIn("private-test-token", str(log.output))
