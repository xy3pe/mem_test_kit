#!/usr/bin/env python3
"""Validated OpenAI-compatible BGE proxy with hot-reload token admission."""

from __future__ import annotations

import argparse
import json
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import requests

from proxy_runtime import (
    DynamicConcurrencyLimiter,
    HotReloadConfigWatcher,
    KeyPool,
    RollingRateLimiter,
    RuntimeConfig,
    RuntimeStateStore,
)


def _estimate_embedding_tokens(values: list[str] | str) -> int:
    texts = [values] if isinstance(values, str) else values
    return max(1, math.ceil(sum(len(text.encode("utf-8")) for text in texts) / 3))


class EmbeddingProxyState:
    def __init__(self, args: argparse.Namespace) -> None:
        self.upstream_url = args.upstream_url
        self.model = args.model
        self.dimension = args.dimension
        self.timeout = args.timeout
        self.audit_path = Path(args.audit_jsonl)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.stop_event = threading.Event()
        self.config: RuntimeConfig | None = None
        self.pool: KeyPool | None = None
        self.limiter = DynamicConcurrencyLimiter(0)
        self.queue_semaphore = threading.BoundedSemaphore(256)
        self.rate_limiters: list[RollingRateLimiter] = []
        self.key_indexes: dict[str, int] = {}
        self.rate_scope = "per_token"
        self.watcher = HotReloadConfigWatcher(
            args.runtime_config,
            5.0,
            self.apply_config,
            self.stop_event,
        )
        self.state_store = RuntimeStateStore(args.state_file)
        self.metrics_lock = threading.Lock()
        self.metrics = {
            "requests": 0,
            "texts": 0,
            "successes": 0,
            "failures": 0,
            "upstream_attempts": 0,
            "upstream_429": 0,
            "rate_waits": 0,
            "rate_wait_seconds": 0.0,
            "rotation_429": 0,
            "rotation_auth": 0,
        }
        self.watcher.poll_once()
        if self.pool is not None:
            self.state_store.load(self.pool)
        self.watcher_thread = threading.Thread(
            target=self.watcher.run, name="bge-config-watcher", daemon=True
        )
        self.watcher_thread.start()

    def apply_config(self, config: RuntimeConfig) -> None:
        embedding = config.embedding
        if self.pool is None:
            self.pool = KeyPool(embedding.api_keys)
        else:
            self.pool.replace_config(embedding.api_keys)
        self.limiter.set_limit(embedding.max_upstream_concurrency)
        self.rate_scope = embedding.rate_limit_scope
        self.key_indexes = {key: index for index, key in enumerate(embedding.api_keys)}
        if embedding.rate_limit_scope == "per_token":
            self.rate_limiters = [
                RollingRateLimiter(embedding.rpm_limit, embedding.tpm_limit)
                for _ in embedding.api_keys
            ]
        else:
            self.rate_limiters = [
                RollingRateLimiter(embedding.rpm_limit, embedding.tpm_limit)
            ]
        self.config = config
        self.state_store.save(self.pool)

    def audit(self, event: dict[str, Any]) -> None:
        payload = {"ts": time.time(), **event}
        with self.metrics_lock:
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def bump(self, key: str, amount: int = 1) -> None:
        with self.metrics_lock:
            self.metrics[key] = self.metrics.get(key, 0) + amount

    def rate_limiter(self, key_index: int) -> RollingRateLimiter:
        if self.rate_scope == "per_token":
            return self.rate_limiters[key_index]
        return self.rate_limiters[0]

    def snapshot(self) -> dict[str, Any]:
        if self.pool is None or self.config is None:
            return {"ok": False, "error": "runtime config not loaded"}
        with self.metrics_lock:
            metrics = dict(self.metrics)
        return {
            **metrics,
            "config": self.watcher.snapshot(),
            "key_pool": self.pool.snapshot(),
            "concurrency": self.limiter.snapshot(),
            "rate_limit": {
                "scope": self.rate_scope,
                "windows": [limiter.snapshot() for limiter in self.rate_limiters],
            },
        }


class EmbeddingProxyHandler(BaseHTTPRequestHandler):
    server_version = "CloudEmbeddingProxy/2.0"

    @property
    def state(self) -> EmbeddingProxyState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:
        return

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_json(
                200,
                {
                    "ok": True,
                    "backend": "openai-compatible-cloud-embedding",
                    "model": self.state.model,
                    "dimension": self.state.dimension,
                    "ready": self.state.pool is not None,
                },
            )
            return
        if self.path == "/metrics":
            self.send_json(200, self.state.snapshot())
            return
        if self.path == "/v1/models":
            self.send_json(
                200, {"object": "list", "data": [{"id": self.state.model}]}
            )
            return
        self.send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        if not self.state.queue_semaphore.acquire(timeout=0.1):
            self.send_json(
                503,
                {"error": {"type": "queue_full", "message": "local proxy request queue is full"}},
            )
            return
        try:
            self._do_post()
        finally:
            self.state.queue_semaphore.release()

    def _do_post(self) -> None:
        if self.path != "/v1/embeddings":
            self.send_json(404, {"error": {"message": "not found"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            values = payload.get("input")
            if isinstance(values, str):
                text_count = 1
            elif isinstance(values, list) and all(
                isinstance(item, str) for item in values
            ):
                text_count = len(values)
            else:
                raise ValueError("input must be a string or list of strings")
        except Exception as exc:
            self.send_json(
                400, {"error": {"message": str(exc), "type": "invalid_request"}}
            )
            return

        payload["model"] = self.state.model
        payload.pop("encoding_format", None)
        self.state.bump("requests")
        self.state.bump("texts", text_count)
        started = time.perf_counter()
        estimated_tokens = _estimate_embedding_tokens(values)
        last_status = 502
        last_body: dict[str, Any] = {"error": {"message": "upstream unavailable"}}
        backoffs = (0, 2, 10, 30, 60, 120)

        for _attempt, delay in enumerate(backoffs, start=1):
            if delay:
                time.sleep(delay)
            self.state.bump("upstream_attempts")
            lease = None
            limiter_acquired = False
            try:
                if self.state.pool is None:
                    raise RuntimeError("runtime config not loaded")
                lease = self.state.pool.acquire(wait_for_cooling=True)
                key_index = self.state.key_indexes[lease.record.value]
                self.state.rate_limiter(key_index).acquire(estimated_tokens)
                self.state.limiter.acquire()
                limiter_acquired = True
                response = requests.post(
                    self.state.upstream_url,
                    headers={
                        "Authorization": f"Bearer {lease.record.value}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=self.state.timeout,
                )
                last_status = response.status_code
                try:
                    last_body = response.json()
                except Exception:
                    last_body = {"error": {"message": response.text[:500]}}
                body_text = json.dumps(last_body, ensure_ascii=False)
                is_model_arts = "ModelArts.81011" in body_text
                is_20015 = (
                    response.status_code == 400
                    and str(last_body.get("code", "")) == "20015"
                )
                if response.status_code == 429:
                    self.state.bump("upstream_429")
                    if lease is not None:
                        self.state.pool.mark_rate_limited(
                            lease.record,
                            self.state.config.embedding.rate_limit_cooldown_seconds
                            if self.state.config
                            else 30.0,
                        )
                        self.state.state_store.save(self.state.pool)
                    self.state.bump("rotation_429")
                    continue
                if response.status_code == 401:
                    if lease is not None:
                        self.state.pool.mark_exhausted(lease.record)
                        self.state.state_store.save(self.state.pool)
                    self.state.bump("rotation_auth")
                    continue
                if response.status_code == 403:
                    if lease is not None:
                        self.state.pool.mark_permission_denied(lease.record)
                        self.state.state_store.save(self.state.pool)
                    continue
                if response.status_code == 404:
                    break
                if response.status_code in {503, 504} or is_model_arts or is_20015:
                    continue
                if response.status_code == 200 and not is_model_arts:
                    data = last_body.get("data") or []
                    vectors = [item.get("embedding") or [] for item in data]
                    valid = (
                        len(vectors) == text_count
                        and all(
                            len(vector) == self.state.dimension for vector in vectors
                        )
                        and all(
                            math.isfinite(float(value))
                            for vector in vectors
                            for value in vector
                        )
                    )
                    if not valid:
                        last_status = 502
                        last_body = {
                            "error": {
                                "message": "invalid embedding cardinality/dimension/nonfinite",
                                "type": "invalid_upstream_embedding",
                            }
                        }
                        continue
                    usage = last_body.get("usage") or {}
                    actual_tokens = int(usage.get("total_tokens") or 0)
                    if actual_tokens:
                        self.state.rate_limiter(key_index).calibrate(
                            actual_tokens, estimated_tokens
                        )
                    self.state.bump("successes")
                    self.state.audit(
                        {
                            "event": "embedding_success",
                            "texts": text_count,
                            "elapsed_seconds": time.perf_counter() - started,
                            "dimension": self.state.dimension,
                            "estimated_tokens": estimated_tokens,
                            "actual_tokens": actual_tokens,
                        }
                    )
                    self.send_json(200, last_body)
                    return
                break
            except Exception as exc:
                last_status = 502
                last_body = {
                    "error": {"message": repr(exc), "type": "upstream_exception"}
                }
            finally:
                if lease is not None:
                    lease.release()
                if limiter_acquired:
                    self.state.limiter.release()

        self.state.bump("failures")
        self.state.audit(
            {
                "event": "embedding_failure",
                "texts": text_count,
                "elapsed_seconds": time.perf_counter() - started,
                "status": last_status,
                "error": last_body.get("error"),
            }
        )
        self.send_json(
            last_status if 400 <= last_status <= 599 else 502, last_body
        )


class EmbeddingProxyServer(ThreadingHTTPServer):
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--dimension", type=int, required=True)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--runtime-config", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--audit-jsonl", required=True)
    args = parser.parse_args()
    server = EmbeddingProxyServer(("127.0.0.1", args.port), EmbeddingProxyHandler)
    server.state = EmbeddingProxyState(args)
    server.serve_forever()


if __name__ == "__main__":
    main()
