"""Translate the console's scheduled daily completion event to a Feishu bot message."""

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


class FeishuRejected(Exception):
    pass


def baseline_fields(directory: Path) -> tuple[str, str]:
    """Read the same baseline rows as the HTML overview and expand their SUT revisions."""
    summary = directory / "daily-summary.json"
    if not summary.is_file():
        return "暂无", "暂无"
    groups = json.loads(summary.read_text(encoding="utf-8")).get("selection_groups", [])
    commits, scores = [], []
    for group in groups:
        row = next((r for r in group["1_overview"]
                    if r["is_baseline"] and r["subject_id"] == "agent_memory"), None)
        if row is None:
            continue
        commit = row.get("commit")
        detail_path = row.get("report_json")
        if detail_path:
            detail = (directory / detail_path).resolve()
            if detail.is_relative_to(directory.resolve()) and detail.name == "daily_eval_report.json" and detail.is_file():
                subject = json.loads(detail.read_text(encoding="utf-8"))["1_test_subject"]
                if subject.get("subject_id") == "agent_memory" and subject.get("commit"):
                    commit = subject["commit"]
        sha = commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-fA-F]{7,64}", commit) else "暂无"
        percent = row.get("overall_mean_score_percent")
        score = f"{percent:.2f}%" if type(percent) in (int, float) and 0 <= percent <= 100 else "暂无"
        prefix = f"{group['selection_key']} " if len(groups) > 1 else ""
        commits.append(prefix + sha)
        scores.append(prefix + score)
    return " / ".join(commits) or "暂无", " / ".join(scores) or "暂无"


class ReportWebhook:
    def __init__(self, reports: Path, console: str, webhook: str):
        base = urlsplit(console)
        if (base.scheme not in {"https", "http"} or not base.hostname
                or base.username is not None or base.query or base.fragment):
            raise ValueError("Invalid console base URL")
        urls = tuple(dict.fromkeys(line.strip() for line in webhook.splitlines() if line.strip()))
        if not urls or not all(re.fullmatch(r"https://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+", url)
                               for url in urls):
            raise ValueError("Invalid Feishu bot URL")
        self.reports = reports
        self.console = console.rstrip("/")
        self.webhooks = urls

    def deliver(self, event: dict) -> None:
        if event.get("event") != "daily_evaluation_completed":
            return
        batch = event.get("run_date")
        if not isinstance(batch, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:_[0-9]{2}-[0-9]{2}-[0-9]{2})?", batch):
            raise ValueError("Invalid run date")
        directory = self.reports / batch
        suite = directory / ".console-suite" / "suite.json"
        if not suite.is_file():
            return
        if json.loads(suite.read_text(encoding="utf-8")).get("trigger_source") != "daily_schedule":
            return
        if not (directory / "daily-summary.html").is_file():
            raise FileNotFoundError("Scheduled summary unavailable")
        statuses = {"succeeded": "成功", "failed": "失败", "time_boxed": "达到时间上限"}
        status = statuses.get(event.get("status"))
        if status is None:
            raise ValueError("Unknown suite status")
        link = f"{self.console}/daily-reports/{batch}/daily-summary.html"
        commit, accuracy = baseline_fields(directory)
        post = {
            "title": f"agent memory评测日报 · {batch[:10]}",
            "content": [
                [{"tag": "text", "text": f"commitid：{commit}"}],
                [{"tag": "text", "text": f"任务状态：{status}"}],
                [{"tag": "text", "text": f"正确率：{accuracy}"}],
                [{"tag": "text", "text": "报告链接："}, {"tag": "a", "text": link, "href": link}],
            ],
        }
        body = json.dumps({"msg_type": "post", "content": {"post": {"zh_cn": post}}}, ensure_ascii=False)
        failures = []
        with ThreadPoolExecutor() as pool:
            requests = [pool.submit(self._send, url, body.encode()) for url in self.webhooks]
            for recipient, future in enumerate(requests, start=1):
                try:
                    future.result()
                except FeishuRejected as exc:
                    failures.append(f"recipient {recipient}: {exc}")
                else:
                    logging.info("Delivered daily report %s to recipient %d", batch, recipient)
        if failures:
            raise FeishuRejected(", ".join(failures))

    @staticmethod
    def _send(url: str, body: bytes) -> None:
        request = Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=6) as response:
                receipt = json.load(response)
        except (OSError, URLError, ValueError, HTTPException) as exc:
            raise FeishuRejected(type(exc).__name__) from None
        code = receipt.get("code") if isinstance(receipt, dict) else None
        if type(code) is not int or code != 0:
            raise FeishuRejected(f"code={code}" if type(code) is int else "Invalid receipt")


class ReportHandler(BaseHTTPRequestHandler):
    timeout = 8

    def do_POST(self):
        if self.path != "/daily-report":
            self.send_error(404)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_error(415)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 1024 * 1024:
                self.send_error(413)
                return
            event = json.loads(self.rfile.read(length))
            if not isinstance(event, dict):
                raise ValueError("Expected JSON object")
            self.server.webhook.deliver(event)
        except (TypeError, ValueError):
            self.send_error(400)
            return
        except FeishuRejected as exc:
            logging.warning("Feishu delivery failed: %s", exc)
            self.send_error(502)
            return
        except OSError as exc:
            logging.warning("Daily report unavailable: %s", type(exc).__name__)
            self.send_error(503)
            return
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "webhook"
    webhook = ReportWebhook(Path(os.environ["REPORTS_ROOT"]), os.environ["CONSOLE_BASE_URL"],
                            credential.read_text(encoding="utf-8").strip())
    with ThreadingHTTPServer(("127.0.0.1", 18746), ReportHandler) as server:
        server.webhook = webhook
        server.serve_forever()
