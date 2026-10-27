import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from template.gateway.runtime import (
    AdmissionController,
    AdmissionTimeout,
    GatewayHTTPServer,
    GatewayRuntime,
    KeyPool,
    KeyState,
    KeyStateStore,
    RollingRateLimiter,
)


class FakeClock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class KeyPoolTests(unittest.TestCase):
    def test_least_inflight_then_round_robin_and_per_key_cap(self) -> None:
        pool = KeyPool(["a", "b"])
        first = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        second = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        self.assertNotEqual(first.record.value, second.record.value)
        with self.assertRaises(AdmissionTimeout):
            pool.acquire(max_inflight_per_key=1, timeout_seconds=0.01)
        first.release()
        third = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        self.assertEqual(third.record.value, first.record.value)
        second.release()
        third.release()

    def test_cooling_recovers_without_replacing_key(self) -> None:
        clock = FakeClock()
        pool = KeyPool(["a"], now=clock)
        lease = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        pool.mark_rate_limited(lease.record, 60)
        lease.release()
        self.assertEqual(pool.snapshot()["cooling"], 1)
        clock.advance(61)
        recovered = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        self.assertEqual(recovered.record.state, KeyState.ACTIVE)
        recovered.release()

    def test_key_state_methods_report_only_the_first_transition(self) -> None:
        pool = KeyPool(["a"])
        lease = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        try:
            self.assertTrue(pool.mark_rate_limited(lease.record, 60))
            self.assertFalse(pool.mark_rate_limited(lease.record, 60))
            self.assertTrue(pool.mark_quota_exceeded(lease.record, 0.0))
            self.assertFalse(pool.mark_quota_exceeded(lease.record, 0.0))
            self.assertTrue(pool.mark_exhausted(lease.record))
            self.assertFalse(pool.mark_exhausted(lease.record))
        finally:
            lease.release()

    def test_removed_inflight_key_drains_before_removal(self) -> None:
        pool = KeyPool(["a", "b"])
        lease = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        pool.replace_config(["b"])
        self.assertEqual(lease.record.state, KeyState.DRAINING)
        self.assertFalse(pool.mark_rate_limited(lease.record, 60))
        self.assertFalse(pool.mark_quota_exceeded(lease.record, 0.0))
        self.assertFalse(pool.mark_exhausted(lease.record))
        self.assertEqual(pool.snapshot()["draining"], 1)
        lease.release()
        self.assertEqual(pool.snapshot()["total"], 1)

    def test_exhausted_key_cannot_be_revived_by_inflight_429(self) -> None:
        pool = KeyPool(["a"])
        lease = pool.acquire(max_inflight_per_key=1, timeout_seconds=0.1)
        try:
            self.assertTrue(pool.mark_exhausted(lease.record))
            self.assertFalse(pool.mark_rate_limited(lease.record, 60))
            self.assertFalse(pool.mark_quota_exceeded(lease.record, 0.0))
            self.assertEqual(lease.record.state, KeyState.EXHAUSTED)
        finally:
            lease.release()

    def test_state_restores_only_matching_key_generation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "state.json"
            original = KeyPool(["a"])
            lease = original.acquire(
                max_inflight_per_key=1, timeout_seconds=0.1
            )
            original.mark_rate_limited(lease.record, 60)
            lease.release()
            store = KeyStateStore(path)
            store.save(original)

            restored = KeyPool(["a", "b"])
            store.load(restored)
            snapshot = restored.snapshot()
            self.assertEqual(snapshot["cooling"], 1)
            self.assertEqual(snapshot["active"], 1)


class AdmissionTests(unittest.TestCase):
    def test_decrease_keeps_inflight_and_blocks_new_admission(self) -> None:
        limiter = AdmissionController(2)
        limiter.acquire(0.1)
        limiter.acquire(0.1)
        limiter.set_limit(1)
        with self.assertRaises(AdmissionTimeout):
            limiter.acquire(0.01)
        limiter.release()
        with self.assertRaises(AdmissionTimeout):
            limiter.acquire(0.01)
        limiter.release()
        limiter.acquire(0.1)
        limiter.release()


class RuntimeCapacityTests(unittest.TestCase):
    def test_defaults_do_not_cap_embedding_admission_at_100(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            config_path = root / "gateway.json"
            config_path.write_text("{}", encoding="utf-8")
            config = SimpleNamespace(
                api_keys=("key-a",),
                max_upstream_concurrency=128,
                max_inflight_per_key=128,
                rpm_limit=2000,
                tpm_limit=500000,
                rate_limit_scope="per_token",
                revision=1,
            )
            runtime = GatewayRuntime(
                upstream_url="http://127.0.0.1:1/v1/embeddings",
                local_tokens=["mem2-local"],
                config_path=config_path,
                state_file=root / "state.json",
                audit_jsonl=root / "audit.jsonl",
                loader=lambda _path: config,
                default_timeout_seconds=5,
                start_threads=False,
            )
            try:
                self.assertGreaterEqual(GatewayHTTPServer.request_queue_size, 128)
                pool = runtime.client._transport._pool
                self.assertGreater(pool._max_connections, 128)
            finally:
                runtime.close()


class RollingRateLimiterTests(unittest.TestCase):
    def test_rpm_tpm_and_calibration(self) -> None:
        clock = FakeClock()
        limiter = RollingRateLimiter(2, 10, now=clock)
        first = limiter.acquire(4, 0.1)
        first.calibrate(10)
        self.assertEqual(limiter.snapshot()["used_tokens"], 10)
        with self.assertRaises(AdmissionTimeout):
            limiter.acquire(1, 0.01)
        clock.advance(61)
        self.assertEqual(limiter.snapshot()["used_requests"], 0)

    def test_try_acquire_reports_limits_without_waiting(self) -> None:
        clock = FakeClock()
        limiter = RollingRateLimiter(1, 10, now=clock)
        self.assertIsNotNone(limiter.try_acquire(3))
        self.assertIsNone(limiter.try_acquire(1))
        clock.advance(61)
        self.assertIsNotNone(limiter.try_acquire(1))


class JointSchedulingTests(unittest.TestCase):
    def test_rate_limited_key_is_skipped_for_another_key(self) -> None:
        runtime = object.__new__(GatewayRuntime)
        runtime._config_lock = threading.RLock()
        runtime.rate_limiters = {}
        runtime.config = SimpleNamespace(
            max_inflight_per_key=1,
            rpm_limit=1,
            tpm_limit=0,
            rate_limit_scope="per_token",
        )
        pool = KeyPool(["a", "b"])

        first, _ = runtime.acquire_key_and_rate(
            pool=pool,
            config=runtime.config,
            estimated_tokens=1,
            deadline=time.monotonic() + 1,
        )
        self.assertEqual(first.record.value, "a")
        first.release()

        pool.replace_config(["a", "b"])
        second, _ = runtime.acquire_key_and_rate(
            pool=pool,
            config=runtime.config,
            estimated_tokens=1,
            deadline=time.monotonic() + 1,
        )
        self.assertEqual(second.record.value, "b")
        second.release()


if __name__ == "__main__":
    unittest.main()
