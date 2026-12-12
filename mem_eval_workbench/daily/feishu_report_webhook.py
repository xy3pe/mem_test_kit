"""Translate scheduled daily evaluation completion events into Feishu bot posts."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from mem_eval_workbench.daily.routine_origin import PLAN_WEEKLY, batch_origin, is_scheduled_routine

logger = logging.getLogger(__name__)

_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_FEISHU_HOOK_RE = re.compile(r"^https://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+$")
_BATCH_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:_[0-9]{2}-[0-9]{2}-[0-9]{2})?$")
_PLAN_TITLES: dict[str, str] = {PLAN_WEEKLY: "agent memory LoCoMo 周评"}
_DEFAULT_TITLE = "agent memory评测日报"
_STATUS_LABELS: dict[str, str] = {
    "succeeded": "成功",
    "failed": "失败",
    "time_boxed": "达到时间上限",
}


class FeishuRejected(Exception):
    """Raised when one or more Feishu bot webhook deliveries fail or return non-zero code."""


def _resolve_full_commit(directory: Path, row: Mapping[str, Any]) -> Any:
    commit = row.get("commit")
    detail_path = row.get("report_json")
    if not detail_path:
        return commit
    detail = (directory / str(detail_path)).resolve()
    in_root = detail.is_relative_to(directory.resolve())
    if in_root and detail.name == "daily_eval_report.json" and detail.is_file():
        subject = json.loads(detail.read_text(encoding="utf-8")).get("1_test_subject", {})
        if subject.get("subject_id") == "agent_memory" and subject.get("commit"):
            return subject["commit"]
    return commit


def _format_score(percent: Any) -> str:
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        return "暂无"
    return f"{percent:.2f}%" if 0 <= percent <= 100 else "暂无"


def baseline_fields(directory: Path) -> tuple[str, str]:
    """Read the Agent Memory baseline overview rows and expand full SUT revisions."""
    summary = directory / "daily-summary.json"
    if not summary.is_file():
        return "暂无", "暂无"
    groups = json.loads(summary.read_text(encoding="utf-8")).get("selection_groups", [])
    commits: list[str] = []
    scores: list[str] = []
    for group in groups:
        overview = group.get("1_overview", [])
        row = next(
            (r for r in overview if r.get("is_baseline") and r.get("subject_id") == "agent_memory"),
            None,
        )
        if row is None:
            continue
        commit = _resolve_full_commit(directory, row)
        sha = commit if isinstance(commit, str) and _COMMIT_RE.fullmatch(commit) else "暂无"
        score = _format_score(row.get("overall_mean_score_percent"))
        prefix = f"{group['selection_key']} " if len(groups) > 1 else ""
        commits.append(prefix + sha)
        scores.append(prefix + score)
    return " / ".join(commits) or "暂无", " / ".join(scores) or "暂无"


def _validate_console_url(console: str) -> str:
    base = urlsplit(console)
    scheme_ok = base.scheme in {"https", "http"} and bool(base.hostname)
    clean_parts = base.username is None and not base.query and not base.fragment
    if not scheme_ok or not clean_parts:
        raise ValueError("Invalid console base URL")
    return console.rstrip("/")


def _parse_feishu_webhooks(webhook: str) -> tuple[str, ...]:
    urls = tuple(dict.fromkeys(line.strip() for line in webhook.splitlines() if line.strip()))
    if not urls or not all(_FEISHU_HOOK_RE.fullmatch(url) for url in urls):
        raise ValueError("Invalid Feishu bot URL")
    return urls


class ReportWebhook:
    """Validate and forward scheduled daily summary links to configured Feishu bots."""

    def __init__(self, reports: Path, console: str, webhook: str) -> None:
        self.reports = reports
        self.console = _validate_console_url(console)
        self.webhooks = _parse_feishu_webhooks(webhook)

    def _build_post_body(
        self, batch: str, status_label: str, directory: Path, *, title: str = _DEFAULT_TITLE
    ) -> bytes:
        link = f"{self.console}/daily-reports/{batch}/daily-summary.html"
        commit, accuracy = baseline_fields(directory)
        post = {
            "title": f"{title} · {batch[:10]}",
            "content": [
                [{"tag": "text", "text": f"commitid：{commit}"}],
                [{"tag": "text", "text": f"任务状态：{status_label}"}],
                [{"tag": "text", "text": f"正确率：{accuracy}"}],
                [{"tag": "text", "text": "报告链接："}, {"tag": "a", "text": link, "href": link}],
            ],
        }
        payload = {"msg_type": "post", "content": {"post": {"zh_cn": post}}}
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def deliver(self, event: Mapping[str, Any]) -> None:
        """Deliver a scheduled completion event to all configured Feishu bots."""
        if event.get("event") != "daily_evaluation_completed":
            return
        batch = event.get("run_date")
        if not isinstance(batch, str) or not _BATCH_RE.fullmatch(batch):
            raise ValueError("Invalid run date")
        directory = self.reports / batch
        suite = directory / ".console-suite" / "suite.json"
        if not suite.is_file():
            return
        suite_meta = json.loads(suite.read_text(encoding="utf-8"))
        if not is_scheduled_routine(suite_meta):
            return
        if not (directory / "daily-summary.html").is_file():
            raise FileNotFoundError("Scheduled summary unavailable")
        status_label = _STATUS_LABELS.get(str(event.get("status") or ""))
        if status_label is None:
            raise ValueError("Unknown suite status")

        body = self._build_post_body(
            batch,
            status_label,
            directory,
            title=_PLAN_TITLES.get(batch_origin(suite_meta)[0], _DEFAULT_TITLE),
        )
        failures: list[str] = []
        with ThreadPoolExecutor() as pool:
            futures = [pool.submit(self._send, url, body) for url in self.webhooks]
            for recipient, future in enumerate(futures, start=1):
                try:
                    future.result()
                except FeishuRejected as exc:
                    failures.append(f"recipient {recipient}: {exc}")
                else:
                    logger.info("Delivered daily report %s to recipient %d", batch, recipient)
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
        is_int = isinstance(code, int) and not isinstance(code, bool)
        if not is_int or code != 0:
            raise FeishuRejected(f"code={code}" if is_int else "Invalid receipt")


class ReportServer(ThreadingHTTPServer):
    """HTTP server holding the configured ``ReportWebhook`` instance."""

    webhook: ReportWebhook


class ReportHandler(BaseHTTPRequestHandler):
    """Loopback HTTP handler accepting ``POST /daily-report`` webhook events."""

    timeout = 8

    def do_POST(self) -> None:
        if self.path != "/daily-report":
            self.send_error(404)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_error(415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024 * 1024:
                self.send_error(413)
                return
            event = json.loads(self.rfile.read(length))
            if not isinstance(event, dict):
                raise ValueError("Expected JSON object")
            cast(ReportServer, self.server).webhook.deliver(event)
        except (TypeError, ValueError):
            self.send_error(400)
            return
        except FeishuRejected as exc:
            logger.warning("Feishu delivery failed: %s", exc)
            self.send_error(502)
            return
        except OSError as exc:
            logger.warning("Daily report unavailable: %s", type(exc).__name__)
            self.send_error(503)
            return
        self.send_response(204)
        self.end_headers()


def main() -> int:
    """Run the loopback Feishu daily-report webhook relay."""
    logging.basicConfig(level=logging.INFO)
    credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "webhook"
    webhook = ReportWebhook(
        Path(os.environ["REPORTS_ROOT"]),
        os.environ["CONSOLE_BASE_URL"],
        credential.read_text(encoding="utf-8").strip(),
    )
    with ReportServer(("127.0.0.1", 18746), ReportHandler) as server:
        server.webhook = webhook
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
