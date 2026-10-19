import tempfile
import threading
import time
import unittest
from pathlib import Path

from template.runtime_tools.proxy_runtime import (
    ConfigError,
    DynamicConcurrencyLimiter,
    HotReloadConfigWatcher,
    KeyPool,
    KeyState,
    RollingRateLimiter,
    parse_runtime_config,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class KeyPoolTests(unittest.TestCase):
    def test_waits_for_cooling_key_to_recover(self) -> None:
        pool = KeyPool(["a"])
        lease = pool.acquire()
        pool.mark_rate_limited(lease.record, 0.05)
        lease.release()
        recovered = pool.acquire(wait_for_cooling=True)
        self.assertEqual(recovered.record.state, KeyState.ACTIVE)
        recovered.release()

    def test_wait_does_not_retry_exhausted_key(self) -> None:
        pool = KeyPool(["a"])
        lease = pool.acquire()
        pool.mark_exhausted(lease.record)
        lease.release()
        with self.assertRaises(RuntimeError):
            pool.acquire(wait_for_cooling=True)

    def test_rate_limit_cools_and_recovers(self) -> None:
        clock = FakeClock()
        pool = KeyPool(["a"], now=clock)
        lease = pool.acquire()
        pool.mark_rate_limited(lease.record, 60)
        self.assertEqual(lease.record.state, KeyState.COOLING)
        lease.release()
        with self.assertRaises(RuntimeError):
            pool.acquire()
        clock.sleep(61)
        self.assertEqual(pool.acquire().record.state, KeyState.ACTIVE)

    def test_auth_failure_exhausts_key(self) -> None:
        pool = KeyPool(["a", "b"])
        lease = pool.acquire()
        pool.mark_exhausted(lease.record)
        lease.release()
        self.assertEqual(pool.snapshot()["exhausted"], 1)
        self.assertEqual(pool.snapshot()["active"], 1)

    def test_quota_failure_retries_after_fallback(self) -> None:
        clock = FakeClock()
        pool = KeyPool(["a"], now=clock)
        lease = pool.acquire()
        pool.mark_quota_exceeded(lease.record, clock.now + 3600)
        pool.mark_probe_failed(lease.record, clock.now + 3600)
        self.assertEqual(lease.record.state, KeyState.QUOTA_EXCEEDED)
        self.assertEqual(pool.due_quota_keys(), [])
        clock.sleep(3601)
        self.assertEqual(len(pool.due_quota_keys()), 1)

    def test_removed_key_drains_before_removal(self) -> None:
        pool = KeyPool(["a", "b"])
        lease = pool.acquire()
        remaining = [value for value in ["a", "b"] if value != lease.record.value]
        pool.replace_config(remaining)
        self.assertEqual(lease.record.state, KeyState.DRAINING)
        self.assertEqual(pool.snapshot()["draining"], 1)
        lease.release()
        self.assertEqual(pool.snapshot()["draining"], 0)
        self.assertEqual(pool.snapshot()["total"], 1)


class DynamicConcurrencyTests(unittest.TestCase):
    def test_increase_and_decrease(self) -> None:
        limiter = DynamicConcurrencyLimiter(1)
        limiter.acquire()
        self.assertEqual(limiter.snapshot()["active"], 1)
        limiter.set_limit(2)
        limiter.acquire()
        self.assertEqual(limiter.snapshot()["active"], 2)
        limiter.set_limit(1)
        limiter.release()
        self.assertEqual(limiter.snapshot()["active"], 1)
        limiter.release()
        self.assertEqual(limiter.snapshot()["active"], 0)

    def test_zero_pauses_admission(self) -> None:
        limiter = DynamicConcurrencyLimiter(1)
        limiter.set_paused(True)
        thread = threading.Thread(target=limiter.acquire)
        thread.start()
        time.sleep(0.02)
        self.assertEqual(limiter.snapshot()["active"], 0)
        limiter.set_paused(False)
        thread.join(timeout=1)
        self.assertEqual(limiter.snapshot()["active"], 1)
        limiter.release()


class RollingRateLimiterTests(unittest.TestCase):
    def test_request_and_token_limits(self) -> None:
        clock = FakeClock()
        limiter = RollingRateLimiter(2, 10, now=clock)
        limiter.acquire(5)
        limiter.acquire(5)
        snapshot = limiter.snapshot()
        self.assertEqual(snapshot["used_requests"], 2)
        self.assertEqual(snapshot["used_tokens"], 10)
        clock.sleep(61)
        self.assertEqual(limiter.snapshot()["used_tokens"], 0)

    def test_oversize_request_is_rejected(self) -> None:
        limiter = RollingRateLimiter(10, 10)
        with self.assertRaises(ValueError):
            limiter.acquire(11)


class RuntimeConfigTests(unittest.TestCase):
    def test_valid_config(self) -> None:
        config = parse_runtime_config(
            {
                "schema_version": 1,
                "revision": 1,
                "llm": {
                    "api_keys": ["a"],
                    "max_upstream_concurrency": 32,
                    "rate_limit_cooldown_seconds": 60,
                    "quota_reset_time": "00:00",
                    "quota_reset_timezone": "Asia/Shanghai",
                    "quota_fallback_probe_interval_seconds": 3600,
                },
                "embedding": {
                    "api_keys": ["b"],
                    "max_upstream_concurrency": 128,
                    "rpm_limit": 2000,
                    "tpm_limit": 500000,
                    "rate_limit_scope": "per_token",
                    "rate_limit_cooldown_seconds": 30,
                },
            }
        )
        self.assertEqual(config.llm.max_upstream_concurrency, 32)
        self.assertEqual(config.embedding.rpm_limit, 2000)
        self.assertEqual(config.embedding.tpm_limit, 500000)

    def test_duplicate_and_invalid_keys_rejected(self) -> None:
        base = {
            "schema_version": 1,
            "revision": 1,
            "llm": {
                "api_keys": ["a"],
                "max_upstream_concurrency": 32,
            },
            "embedding": {
                "api_keys": ["b"],
                "max_upstream_concurrency": 128,
                "rpm_limit": 2000,
                "tpm_limit": 500000,
            },
        }
        with self.assertRaises(ConfigError):
            parse_runtime_config({**base, "revision": 0})
        with self.assertRaises(ConfigError):
            parse_runtime_config(
                {
                    **base,
                    "llm": {**base["llm"], "api_keys": ["a", "a"]},
                }
            )


class HotReloadTests(unittest.TestCase):
    def test_revision_must_increase(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                """
                {
                  "schema_version": 1,
                  "revision": 1,
                  "llm": {"api_keys": ["a"], "max_upstream_concurrency": 32},
                  "embedding": {"api_keys": ["b"], "max_upstream_concurrency": 128,
                                "rpm_limit": 2000, "tpm_limit": 500000}
                }
                """
            )
            watcher = HotReloadConfigWatcher(
                path, 0.01, lambda config: None, threading.Event()
            )
            self.assertTrue(watcher.poll_once())
            self.assertFalse(watcher.poll_once())
            self.assertEqual(watcher.reload_failures, 0)


if __name__ == "__main__":
    unittest.main()
