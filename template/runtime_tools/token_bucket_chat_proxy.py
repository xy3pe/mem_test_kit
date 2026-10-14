#!/usr/bin/env python3
"""Transparent OpenAI chat proxy with a shared rolling TPM guard.

The proxy intentionally does not rewrite prompts, generation parameters, or
thinking controls.  It only serializes admission against a rolling token
budget, retries transient upstream failures, and records content-free metrics.
"""

from __future__ import annotations

import argparse
import json
import math
import threading
import time
from collections import Counter, defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import tiktoken


TRANSIENT_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def _category(payload: dict[str, Any]) -> str:
    text = "\n".join(
        str(message.get("content", ""))
        for message in payload.get("messages") or []
    ).lower()
    if "output only a json array" in text and "source_id" in text:
        return "extract"
    if "layered disclosure" in text or "l0" in text and "l1" in text:
        return "layer_annotate"
    if "answer judge" in text:
        return "judge"
    if "memory" in text and "question" in text:
        return "answer"
    return "other"


def _estimate_prompt_tokens(payload: dict[str, Any], model: str) -> int:
    try:
        encoding = tiktoken.encoding_for_model(model)
    except KeyError:
        encoding = tiktoken.get_encoding("o200k_base")
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Provider chat templates add hidden tokens. Keep 15% admission headroom.
    return math.ceil((len(encoding.encode(serialized)) + 32) * 1.15)


def _has_content(response: httpx.Response) -> bool:
    if response.status_code >= 400:
        return False
    try:
        payload = response.json()
        choices = payload.get("choices") or []
        content = choices[0].get("message", {}).get("content") if choices else None
    except (json.JSONDecodeError, AttributeError, IndexError, TypeError):
        return False
    return isinstance(content, str) and bool(content.strip())


def _permanent_budget_error(status: int, body: str) -> bool:
    lowered = body.lower()
    return status == 429 and (
        "budget_exceeded" in lowered or "budget has been exceeded" in lowered
    )


class RollingTokenBucket:
    """Optional blocking rolling-window admission based on token estimates."""

    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        if limit > 0 and window_seconds <= 0:
            raise ValueError("window must be positive")
        self.limit = max(0, int(limit))
        self.enabled = self.limit > 0
        self.window_seconds = float(window_seconds)
        self._condition = threading.Condition()
        self._entries: deque[tuple[float, int]] = deque()
        self._used = 0
        self.wait_count = 0
        self.wait_seconds = 0.0
        self.peak_reserved = 0
        self.oversize_requests = 0

    def _purge(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._entries and self._entries[0][0] <= cutoff:
            _timestamp, tokens = self._entries.popleft()
            self._used -= tokens

    def acquire(self, requested_tokens: int) -> dict[str, float | int]:
        requested = max(1, int(requested_tokens))
        if not self.enabled:
            return {
                "requested_tokens": requested,
                "charged_tokens": 0,
                "window_reserved_tokens": 0,
                "wait_seconds": 0.0,
            }
        charged = min(requested, self.limit)
        if requested > self.limit:
            with self._condition:
                self.oversize_requests += 1
        started = time.monotonic()
        waited = False
        with self._condition:
            while True:
                now = time.monotonic()
                self._purge(now)
                if self._used + charged <= self.limit:
                    self._entries.append((now, charged))
                    self._used += charged
                    self.peak_reserved = max(self.peak_reserved, self._used)
                    break
                waited = True
                expires_at = self._entries[0][0] + self.window_seconds
                self._condition.wait(timeout=max(0.05, expires_at - now))
            elapsed = time.monotonic() - started
            if waited:
                self.wait_count += 1
                self.wait_seconds += elapsed
            return {
                "requested_tokens": requested,
                "charged_tokens": charged,
                "window_reserved_tokens": self._used,
                "wait_seconds": elapsed,
            }

    def snapshot(self) -> dict[str, Any]:
        if not self.enabled:
            return {
                "enabled": False,
                "limit": None,
                "window_seconds": None,
                "reserved": 0,
                "entries": 0,
                "wait_count": 0,
                "wait_seconds": 0.0,
                "peak_reserved": 0,
                "oversize_requests": 0,
            }
        with self._condition:
            self._purge(time.monotonic())
            return {
                "enabled": True,
                "limit": self.limit,
                "window_seconds": self.window_seconds,
                "reserved": self._used,
                "entries": len(self._entries),
                "wait_count": self.wait_count,
                "wait_seconds": self.wait_seconds,
                "peak_reserved": self.peak_reserved,
                "oversize_requests": self.oversize_requests,
            }


class Metrics:
    def __init__(self, audit_path: str) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.audit_path = Path(audit_path) if audit_path else None
        self.sequence = 0
        self.logical_requests = 0
        self.upstream_attempts = 0
        self.transient_retries = 0
        self.empty_retries = 0
        self.exhausted = 0
        self.statuses: Counter[str] = Counter()
        self.categories: dict[str, Counter[str]] = defaultdict(Counter)
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cached_tokens = 0
        self.reasoning_tokens = 0
        self.api_seconds = 0.0

    def audit(self, row: dict[str, Any]) -> None:
        if self.audit_path is None:
            return
        with self._lock:
            self.sequence += 1
            payload = {"sequence": self.sequence, "timestamp": time.time(), **row}
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def logical_start(self, category: str) -> None:
        with self._lock:
            self.logical_requests += 1
            self.categories[category]["logical_requests"] += 1

    def retry(self, category: str, *, empty: bool = False) -> None:
        with self._lock:
            self.transient_retries += 1
            self.categories[category]["transient_retries"] += 1
            if empty:
                self.empty_retries += 1

    def record_attempt(self, status: int | str) -> None:
        with self._lock:
            self.upstream_attempts += 1
            self.statuses[str(status)] += 1

    def complete(
        self,
        category: str,
        seconds: float,
        usage: dict[str, Any],
        *,
        exhausted: bool = False,
    ) -> None:
        prompt_details = usage.get("prompt_tokens_details") or {}
        completion_details = usage.get("completion_tokens_details") or {}
        with self._lock:
            self.api_seconds += seconds
            self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
            self.completion_tokens += int(usage.get("completion_tokens") or 0)
            self.cached_tokens += int(prompt_details.get("cached_tokens") or 0)
            self.reasoning_tokens += int(
                completion_details.get("reasoning_tokens")
                or usage.get("reasoning_tokens")
                or 0
            )
            self.categories[category]["completed"] += int(not exhausted)
            self.categories[category]["exhausted"] += int(exhausted)
            if exhausted:
                self.exhausted += 1

    def snapshot(self, bucket: RollingTokenBucket) -> dict[str, Any]:
        with self._lock:
            return {
                "started_at": self.started_at,
                "wall_seconds": time.time() - self.started_at,
                "logical_requests": self.logical_requests,
                "upstream_attempts": self.upstream_attempts,
                "transient_retries": self.transient_retries,
                "empty_retries": self.empty_retries,
                "exhausted": self.exhausted,
                "statuses": dict(self.statuses),
                "categories": {k: dict(v) for k, v in self.categories.items()},
                "usage": {
                    "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                    "cached_tokens": self.cached_tokens,
                    "reasoning_tokens": self.reasoning_tokens,
                },
                "api_seconds": self.api_seconds,
                "token_bucket": bucket.snapshot(),
            }


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        upstream_url: str,
        upstream_key: str,
        upstream_model: str,
        local_token: str,
        timeout: float,
        max_concurrency: int,
        token_limit: int,
        token_window_seconds: float,
        retry_attempts: int,
        retry_max_elapsed: float,
        audit_path: str,
    ) -> None:
        self.upstream_url = upstream_url.rstrip("/") + "/chat/completions"
        self.upstream_key = upstream_key
        self.upstream_model = upstream_model
        self.local_token = local_token
        self.timeout = timeout
        self.max_concurrency = max_concurrency
        self.retry_attempts = max(1, retry_attempts)
        self.retry_max_elapsed = max(0.0, retry_max_elapsed)
        self.bucket = RollingTokenBucket(token_limit, token_window_seconds)
        self.metrics = Metrics(audit_path)
        self.semaphore = threading.BoundedSemaphore(max_concurrency)
        self.client = httpx.Client(timeout=timeout)
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: ProxyServer

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}", flush=True)

    def _authorized(self) -> bool:
        return self.headers.get("Authorization", "") == f"Bearer {self.server.local_token}"

    def _bytes(self, status: int, data: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self._bytes(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json",
        )

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(
                200,
                {
                    "status": "ok",
                    "upstream_model": self.server.upstream_model,
                    "transparent": True,
                    "max_concurrency": self.server.max_concurrency,
                    "token_bucket": self.server.bucket.snapshot(),
                    "retry_attempts": self.server.retry_attempts,
                    "retry_max_elapsed": self.server.retry_max_elapsed,
                },
            )
            return
        if self.path == "/metrics" and self._authorized():
            self._json(200, self.server.metrics.snapshot(self.server.bucket))
            return
        if self.path == "/v1/models":
            self._json(
                200,
                {"object": "list", "data": [{"id": self.server.upstream_model}]},
            )
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "invalid JSON"})
            return
        payload["model"] = self.server.upstream_model
        category = _category(payload)
        self.server.metrics.logical_start(category)
        prompt_estimate = _estimate_prompt_tokens(payload, self.server.upstream_model)
        completion_reserve = max(0, int(payload.get("max_tokens") or 0))
        charge = prompt_estimate + completion_reserve
        started = time.monotonic()
        response: httpx.Response | None = None
        last_exception: Exception | None = None
        attempts = 0
        while attempts < self.server.retry_attempts:
            if (
                self.server.retry_max_elapsed > 0
                and time.monotonic() - started >= self.server.retry_max_elapsed
            ):
                break
            admission = self.server.bucket.acquire(charge)
            attempts += 1
            attempt_started = time.monotonic()
            try:
                with self.server.semaphore:
                    response = self.server.client.post(
                        self.server.upstream_url,
                        headers={"Authorization": f"Bearer {self.server.upstream_key}"},
                        json=payload,
                        timeout=self.server.timeout,
                    )
                last_exception = None
                self.server.metrics.record_attempt(response.status_code)
            except Exception as exc:  # noqa: BLE001
                response = None
                last_exception = exc
                self.server.metrics.record_attempt(type(exc).__name__)

            empty = response is not None and response.status_code < 400 and not _has_content(response)
            transient = (
                response is None
                or empty
                or (
                    response.status_code in TRANSIENT_STATUSES
                    and not _permanent_budget_error(response.status_code, response.text)
                )
            )
            self.server.metrics.audit(
                {
                    "event": "upstream_attempt",
                    "category": category,
                    "attempt": attempts,
                    "status": response.status_code if response is not None else None,
                    "error_type": type(last_exception).__name__ if last_exception else None,
                    "empty_completion": empty,
                    "estimated_prompt_tokens": prompt_estimate,
                    "reserved_completion_tokens": completion_reserve,
                    "admission": admission,
                    "api_seconds": time.monotonic() - attempt_started,
                }
            )
            if not transient:
                break
            if attempts >= self.server.retry_attempts:
                break
            self.server.metrics.retry(category, empty=empty)
            if response is not None and response.status_code == 429:
                delay = min(300.0, 60.0 * (2 ** (attempts - 1)))
            else:
                delay = min(60.0, 5.0 * (2 ** (attempts - 1)))
            remaining = self.server.retry_max_elapsed - (time.monotonic() - started)
            if self.server.retry_max_elapsed > 0 and remaining <= delay:
                break
            time.sleep(delay)

        elapsed = time.monotonic() - started
        if response is None:
            self.server.metrics.complete(category, elapsed, {}, exhausted=True)
            self._json(
                502,
                {"error": {"type": type(last_exception).__name__ if last_exception else "RetryExhausted"}},
            )
            return
        usage: dict[str, Any] = {}
        try:
            usage = dict(response.json().get("usage") or {})
        except (json.JSONDecodeError, AttributeError, TypeError):
            pass
        exhausted = response.status_code in TRANSIENT_STATUSES or (
            response.status_code < 400 and not _has_content(response)
        )
        self.server.metrics.complete(category, elapsed, usage, exhausted=exhausted)
        downstream_status = response.status_code
        downstream_data = response.content
        if response.status_code < 400 and not _has_content(response):
            downstream_status = 502
            downstream_data = json.dumps(
                {"error": {"type": "upstream_empty_completion", "code": "upstream_empty_completion"}}
            ).encode("utf-8")
        if _permanent_budget_error(response.status_code, response.text):
            downstream_status = 400
            downstream_data = json.dumps(
                {"error": {"type": "upstream_budget_exceeded", "code": "upstream_budget_exceeded"}}
            ).encode("utf-8")
        self._bytes(
            downstream_status,
            downstream_data,
            response.headers.get("content-type", "application/json"),
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream-base-url", required=True)
    parser.add_argument("--upstream-api-key-file", required=True)
    parser.add_argument("--upstream-model", required=True)
    parser.add_argument("--local-token", default="mem2-local")
    parser.add_argument("--timeout", type=float, default=1800.0)
    parser.add_argument("--max-upstream-concurrency", type=int, default=4)
    parser.add_argument(
        "--tpm-limit",
        type=int,
        default=0,
        help="Local rolling TPM guard; <=0 disables it.",
    )
    parser.add_argument("--token-window-seconds", type=float, default=60.0)
    parser.add_argument("--retry-max-attempts", type=int, default=8)
    parser.add_argument("--retry-max-elapsed-seconds", type=float, default=1800.0)
    parser.add_argument("--audit-jsonl", default="")
    args = parser.parse_args()
    key = Path(args.upstream_api_key_file).read_text(encoding="utf-8").strip()
    if not key:
        parser.error("upstream API key file is empty")
    server = ProxyServer(
        (args.host, args.port),
        upstream_url=args.upstream_base_url,
        upstream_key=key,
        upstream_model=args.upstream_model,
        local_token=args.local_token,
        timeout=max(0.1, args.timeout),
        max_concurrency=max(1, args.max_upstream_concurrency),
        token_limit=max(0, args.tpm_limit),
        token_window_seconds=max(0.1, args.token_window_seconds),
        retry_attempts=max(1, args.retry_max_attempts),
        retry_max_elapsed=max(0.0, args.retry_max_elapsed_seconds),
        audit_path=args.audit_jsonl,
    )
    print(
        json.dumps(
            {
                "status": "ready",
                "port": args.port,
                "upstream_model": args.upstream_model,
                "transparent": True,
                "max_upstream_concurrency": max(1, args.max_upstream_concurrency),
                "tpm_limit": args.tpm_limit if args.tpm_limit > 0 else None,
                "token_bucket_enabled": args.tpm_limit > 0,
                "token_window_seconds": max(0.1, args.token_window_seconds),
                "retry_max_attempts": max(1, args.retry_max_attempts),
                "retry_max_elapsed_seconds": max(0.0, args.retry_max_elapsed_seconds),
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.client.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
