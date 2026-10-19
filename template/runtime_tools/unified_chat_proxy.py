#!/usr/bin/env python3
"""Single-process OpenAI-compatible chat proxy with hot-reload token routing."""

from __future__ import annotations

import argparse
import json
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from proxy_runtime import (
    DynamicConcurrencyLimiter,
    HotReloadConfigWatcher,
    KeyPool,
    KeyState,
    RuntimeConfig,
    RuntimeStateStore,
    next_quota_reset_epoch,
)


TRANSIENT_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def is_quota_exceeded(status_code: int, body: str) -> bool:
    lowered = body.lower()
    return status_code == 429 and (
        "budget_exceeded" in lowered or "budget has been exceeded" in lowered
    )


def has_usable_content(payload: dict[str, Any]) -> bool:
    choices = payload.get("choices") or []
    if not choices:
        return False
    message = choices[0].get("message") or {}
    return bool(str(message.get("content") or "").strip() or message.get("tool_calls"))


class ChatProxyState:
    def __init__(self, args: argparse.Namespace) -> None:
        self.upstream_url = args.upstream_base_url.rstrip("/") + "/chat/completions"
        self.upstream_model = args.upstream_model
        self.local_tokens = {
            "mem2-extract": args.extract_reasoning_effort,
            "mem2-qa": args.answer_judge_reasoning_effort,
        }
        self.token_limit_enabled = args.token_limit_enabled == "true"
        self.max_output_tokens = max(0, args.max_output_tokens)
        self.timeout = args.timeout
        self.retry_attempts = max(1, args.transient_retry_max_attempts)
        self.retry_base_seconds = max(0.0, args.transient_retry_base_seconds)
        self.retry_max_seconds = max(0.0, args.transient_retry_max_seconds)
        self.retry_max_elapsed_seconds = max(
            0.0, args.transient_retry_max_elapsed_seconds
        )
        self.audit_path = Path(args.audit_jsonl)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.stop_event = threading.Event()
        self.config: RuntimeConfig | None = None
        self.pool: KeyPool | None = None
        self.limiter = DynamicConcurrencyLimiter(0)
        self.queue_semaphore = threading.BoundedSemaphore(256)
        self.watcher = HotReloadConfigWatcher(
            args.runtime_config,
            5.0,
            self.apply_config,
            self.stop_event,
        )
        self.state_store = RuntimeStateStore(args.state_file)
        self.metrics_lock = threading.Lock()
        self.sequence = 0
        self.started_at = time.time()
        self.logical_requests = 0
        self.upstream_attempts = 0
        self.transient_retries = 0
        self.empty_retries = 0
        self.rate_limit_rotations = 0
        self.quota_rotations = 0
        self.auth_rotations = 0
        self.probe_attempts = 0
        self.probe_successes = 0
        self.probe_failures = 0
        self.categories: dict[str, defaultdict[str, float]] = defaultdict(
            lambda: defaultdict(float)
        )
        self.watcher.poll_once()
        if self.pool is not None:
            self.state_store.load(self.pool)
        self.watcher_thread = threading.Thread(
            target=self.watcher.run, name="llm-config-watcher", daemon=True
        )
        self.watcher_thread.start()
        self.probe_thread = threading.Thread(
            target=self.run_quota_probes, name="llm-quota-probe", daemon=True
        )
        self.probe_thread.start()

    def apply_config(self, config: RuntimeConfig) -> None:
        if self.pool is None:
            self.pool = KeyPool(config.llm.api_keys)
        else:
            self.pool.replace_config(config.llm.api_keys)
        self.limiter.set_limit(config.llm.max_upstream_concurrency)
        self.config = config
        self.state_store.save(self.pool)

    def audit(self, row: dict[str, Any]) -> None:
        with self.metrics_lock:
            self.sequence += 1
            payload = {
                "sequence": self.sequence,
                "timestamp": time.time(),
                **row,
            }
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def bump(self, key: str, amount: float = 1) -> None:
        with self.metrics_lock:
            if key.endswith("_seconds"):
                self.__dict__[key] = self.__dict__.get(key, 0.0) + amount
            else:
                self.__dict__[key] = self.__dict__.get(key, 0) + amount

    def reset_metrics(self) -> None:
        with self.metrics_lock:
            self.logical_requests = 0
            self.upstream_attempts = 0
            self.transient_retries = 0
            self.empty_retries = 0
            self.rate_limit_rotations = 0
            self.quota_rotations = 0
            self.auth_rotations = 0
            self.probe_attempts = 0
            self.probe_successes = 0
            self.probe_failures = 0
            self.categories.clear()

    def category(self, payload: dict[str, Any]) -> str:
        text = "\n".join(
            str(message.get("content", ""))
            for message in payload.get("messages") or []
        ).lower()
        if "extract facts, events, preferences, and context" in text:
            return "extract"
        if "generate layered disclosure views" in text:
            return "layer_annotate"
        if "dedup" in text or ("duplicate" in text and "memory" in text):
            return "dedup"
        if "memory content merger" in text:
            return "merge"
        if "you are an answer judge" in text:
            return "judge"
        if "you are an ai research assistant" in text:
            return "answer"
        return "other"

    def prepare_payload(
        self, payload: dict[str, Any], local_token: str
    ) -> dict[str, Any]:
        payload["model"] = self.upstream_model
        reasoning = self.local_tokens.get(local_token, "")
        if reasoning:
            payload["reasoning_effort"] = reasoning
        if not self.token_limit_enabled:
            payload.pop("max_tokens", None)
            payload.pop("max_completion_tokens", None)
        elif self.max_output_tokens > 0:
            payload.pop("max_completion_tokens", None)
            requested = payload.get("max_tokens")
            payload["max_tokens"] = min(
                int(requested) if requested is not None else self.max_output_tokens,
                self.max_output_tokens,
            )
        return payload

    def retry_delay(self, attempt: int) -> float:
        if self.retry_base_seconds <= 0 or self.retry_max_seconds <= 0:
            return 0.0
        return min(
            self.retry_max_seconds,
            self.retry_base_seconds * (2 ** max(0, attempt - 1)),
        )

    def run_quota_probes(self) -> None:
        while not self.stop_event.wait(1.0):
            if self.config is None or self.pool is None:
                continue
            for record in self.pool.due_quota_keys():
                self.probe_attempts += 1
                self.pool.mark_probing(record)
                try:
                    response = httpx.post(
                        self.upstream_url,
                        headers={"Authorization": f"Bearer {record.value}"},
                        json={
                            "model": self.upstream_model,
                            "messages": [
                                {"role": "user", "content": "proxy quota probe"}
                            ],
                        },
                        timeout=min(30.0, self.timeout),
                    )
                    if response.status_code == 200 and has_usable_content(
                        response.json()
                    ):
                        self.pool.mark_active(record)
                        self.state_store.save(self.pool)
                        self.probe_successes += 1
                        self.audit(
                            {
                                "event": "quota_probe_success",
                                "key_id": record.opaque_id,
                            }
                        )
                        continue
                    if response.status_code in {401, 403}:
                        self.pool.mark_exhausted(record)
                        self.state_store.save(self.pool)
                        self.probe_failures += 1
                        self.audit(
                            {
                                "event": "quota_probe_auth_failure",
                                "key_id": record.opaque_id,
                                "status": response.status_code,
                            }
                        )
                        continue
                    self.pool.mark_probe_failed(
                        record,
                        time.monotonic()
                        + self.config.llm.quota_fallback_probe_interval_seconds,
                    )
                    self.state_store.save(self.pool)
                    self.probe_failures += 1
                    self.audit(
                        {
                            "event": "quota_probe_failure",
                            "key_id": record.opaque_id,
                            "status": response.status_code,
                        }
                    )
                except Exception as exc:
                    self.pool.mark_probe_failed(
                        record,
                        time.monotonic()
                        + self.config.llm.quota_fallback_probe_interval_seconds,
                    )
                    self.state_store.save(self.pool)
                    self.probe_failures += 1
                    self.audit(
                        {
                            "event": "quota_probe_exception",
                            "key_id": record.opaque_id,
                            "error_type": type(exc).__name__,
                        }
                    )

    def snapshot(self) -> dict[str, Any]:
        if self.pool is None or self.config is None:
            return {"ok": False, "error": "runtime config not loaded"}
        with self.metrics_lock:
            categories = {
                name: dict(values) for name, values in self.categories.items()
            }
        return {
            "started_at": self.started_at,
            "logical_requests": self.logical_requests,
            "upstream_attempts": self.upstream_attempts,
            "transient_retries": self.transient_retries,
            "empty_retries": self.empty_retries,
            "categories": categories,
            "config": self.watcher.snapshot(),
            "key_pool": self.pool.snapshot(),
            "concurrency": self.limiter.snapshot(),
            "rotation": {
                "rate_limit_rotations": self.rate_limit_rotations,
                "quota_rotations": self.quota_rotations,
                "auth_rotations": self.auth_rotations,
            },
            "probe": {
                "attempts": self.probe_attempts,
                "successes": self.probe_successes,
                "failures": self.probe_failures,
            },
        }


class ChatProxyHandler(BaseHTTPRequestHandler):
    server_version = "UnifiedChatProxy/1.0"

    @property
    def state(self) -> ChatProxyState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:
        return

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._json(
                200,
                {
                    "ok": True,
                    "model": self.state.upstream_model,
                    "ready": self.state.pool is not None,
                },
            )
            return
        if self.path == "/metrics":
            self._json(200, self.state.snapshot())
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        if self.path == "/metrics/reset":
            auth = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if auth not in self.state.local_tokens:
                self._json(401, {"error": {"message": "invalid local token"}})
                return
            self.state.reset_metrics()
            self._json(200, {"ok": True})
            return
        if not self.state.queue_semaphore.acquire(timeout=0.1):
            self._json(
                503,
                {"error": {
                    "type": "queue_full",
                    "code": "queue_full",
                    "message": "local proxy request queue is full",
                }},
            )
            return
        try:
            self._do_post()
        finally:
            self.state.queue_semaphore.release()

    def _do_post(self) -> None:
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": {"message": "not found"}})
            return
        auth = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if auth not in self.state.local_tokens:
            self._json(401, {"error": {"message": "invalid local token"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception as exc:
            self._json(400, {"error": {"message": str(exc)}})
            return

        category = self.state.category(payload)
        payload = self.state.prepare_payload(payload, auth)
        self.state.logical_requests += 1
        started = time.perf_counter()
        response: httpx.Response | None = None
        last_error: Exception | None = None
        attempts = 0

        while attempts < self.state.retry_attempts:
            attempts += 1
            if (
                self.state.retry_max_elapsed_seconds > 0
                and time.perf_counter() - started
                >= self.state.retry_max_elapsed_seconds
            ):
                break
            lease = None
            limiter_acquired = False
            try:
                self.state.limiter.acquire()
                limiter_acquired = True
                if self.state.pool is None:
                    raise RuntimeError("runtime config not loaded")
                lease = self.state.pool.acquire(wait_for_cooling=True)
                self.state.upstream_attempts += 1
                response = httpx.post(
                    self.state.upstream_url,
                    headers={"Authorization": f"Bearer {lease.record.value}"},
                    json=payload,
                    timeout=self.state.timeout,
                )
                if response.status_code == 429 and is_quota_exceeded(
                    response.status_code, response.text
                ):
                    reset_at = next_quota_reset_epoch(
                        self.state.config.llm.quota_reset_time,
                        self.state.config.llm.quota_reset_timezone,
                    )
                    reset_at = time.monotonic() + max(
                        0.0, reset_at - time.time()
                    )
                    self.state.pool.mark_quota_exceeded(lease.record, reset_at)
                    self.state.state_store.save(self.state.pool)
                    self.state.quota_rotations += 1
                    self.state.audit(
                        {
                            "event": "upstream_key_quota_exceeded",
                            "category": category,
                            "key_id": lease.record.opaque_id,
                        }
                    )
                    continue
                if response.status_code == 429:
                    self.state.pool.mark_rate_limited(
                        lease.record,
                        self.state.config.llm.rate_limit_cooldown_seconds,
                    )
                    self.state.state_store.save(self.state.pool)
                    self.state.rate_limit_rotations += 1
                    self.state.audit(
                        {
                            "event": "upstream_key_rate_limited",
                            "category": category,
                            "key_id": lease.record.opaque_id,
                        }
                    )
                    continue
                if response.status_code in {401, 403}:
                    self.state.pool.mark_exhausted(lease.record)
                    self.state.state_store.save(self.state.pool)
                    self.state.auth_rotations += 1
                    self.state.audit(
                        {
                            "event": "upstream_key_auth_failure",
                            "category": category,
                            "key_id": lease.record.opaque_id,
                            "status": response.status_code,
                        }
                    )
                    continue
                if response.status_code in TRANSIENT_STATUSES:
                    self.state.transient_retries += 1
                    time.sleep(self.state.retry_delay(attempts))
                    continue
                if 200 <= response.status_code < 300 and not has_usable_content(
                    response.json()
                ):
                    self.state.empty_retries += 1
                    time.sleep(self.state.retry_delay(attempts))
                    continue
                break
            except Exception as exc:
                last_error = exc
                response = None
                if isinstance(exc, RuntimeError) and "no active" in str(exc):
                    last_error = None
                    break
                self.state.transient_retries += 1
                time.sleep(self.state.retry_delay(attempts))
            finally:
                if lease is not None:
                    lease.release()
                if limiter_acquired:
                    self.state.limiter.release()

        if response is None:
            if last_error is not None:
                self._json(
                    502,
                    {
                        "error": {
                            "type": "upstream_exception",
                            "message": repr(last_error),
                        }
                    },
                )
            else:
                self._json(
                    503,
                    {
                        "error": {
                            "type": "pool_unavailable",
                            "code": "pool_unavailable",
                            "message": "no active upstream key or retry budget exhausted",
                        }
                    },
                )
            return

        elapsed = time.perf_counter() - started
        usage = response.json().get("usage") or {}
        with self.state.metrics_lock:
            values = self.state.categories[category]
            values["requests"] += 1
            values["seconds"] += elapsed
            values["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
            values["completion_tokens"] += int(usage.get("completion_tokens") or 0)
        self.state.audit(
            {
                "category": category,
                "status": response.status_code,
                "upstream_attempts": attempts,
                "elapsed_seconds": elapsed,
                "usage": usage,
            }
        )
        self._json(response.status_code, response.json())


class ChatProxyServer(ThreadingHTTPServer):
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream-base-url", required=True)
    parser.add_argument("--upstream-model", required=True)
    parser.add_argument("--extract-reasoning-effort", default="low")
    parser.add_argument("--answer-judge-reasoning-effort", default="high")
    parser.add_argument(
        "--token-limit-enabled", choices=("true", "false"), default="true"
    )
    parser.add_argument("--max-output-tokens", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=1800.0)
    parser.add_argument("--transient-retry-max-attempts", type=int, default=12)
    parser.add_argument("--transient-retry-base-seconds", type=float, default=1.0)
    parser.add_argument("--transient-retry-max-seconds", type=float, default=60.0)
    parser.add_argument("--transient-retry-max-elapsed-seconds", type=float, default=1800.0)
    parser.add_argument("--runtime-config", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--audit-jsonl", required=True)
    args = parser.parse_args()
    server = ChatProxyServer(("127.0.0.1", args.port), ChatProxyHandler)
    server.state = ChatProxyState(args)
    server.serve_forever()


if __name__ == "__main__":
    main()
