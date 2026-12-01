"""Unit tests for daily retention & backend/disk cleanup (`daily_prune.py`)."""

from __future__ import annotations

import fcntl
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
TEMPLATE_DIR = REPO_ROOT / "template"
for p in (str(MINI8_DIR), str(TEMPLATE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from daily_prune import PRUNED_MANIFEST_NAME, prune_reports_root  # noqa: E402
from daily_runner import main as runner_main  # noqa: E402
from evaluation.contracts.memory_store import (  # noqa: E402
    ElasticsearchMemoryLocator,
    MemoryStoreAllocation,
    MilvusMemoryLocator,
    RedisMemoryLocator,
    ScopeIdentity,
)
from evaluation.control.memory_store_lifecycle import MemoryStoreLifecycle  # noqa: E402
from evaluation.storage.artifact_store import ArtifactStore  # noqa: E402
from evaluation.storage.run_store import RunStore  # noqa: E402


def _write_valid_report(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 1,
        "1_test_subject": {"subject_id": "agent_memory"},
        "2_config_group": {"config_group": "baseline_top50"},
        "3_question_results_and_accuracy": {"overall_accuracy": {}},
        "4_question_token_usage_by_stage": {"totals_by_stage": {}},
        "5_question_duration_by_stage": {"summary": {}},
        "6_cache_hit_rate_stats": {},
    }
    (run_dir / "daily_eval_report.json").write_text(
        json.dumps(doc, indent=2) + "\n", encoding="utf-8"
    )
    (run_dir / "daily_eval_report.md").write_text("# report\n", encoding="utf-8")
    (run_dir / "daily_eval_report.html").write_text("<html/>\n", encoding="utf-8")
    (run_dir / "run-spec.json").write_text('{"run_id": "r1"}\n', encoding="utf-8")


class _FakeRedis:
    def __init__(self, deleted: list[str]) -> None:
        self._deleted = deleted

    def scan_iter(self, match: str = "*", count: int = 1000):
        return [f"{match}:k1".encode("utf-8")]

    def delete(self, *keys):
        self._deleted.extend(
            k.decode("utf-8") if isinstance(k, bytes) else str(k) for k in keys
        )
        return len(keys)


class _FakeES:
    class _Indices:
        def __init__(self, deleted: list[str]) -> None:
            self._deleted = deleted

        def exists(self, index: str) -> bool:
            return True

        def delete(self, index, ignore=None, ignore_unavailable: bool = True):
            if isinstance(index, (list, tuple)):
                self._deleted.extend(str(i) for i in index)
            else:
                self._deleted.append(str(index))
            return {"acknowledged": True}

    def __init__(self, deleted: list[str]) -> None:
        self.indices = self._Indices(deleted)


class _FakeMilvus:
    def __init__(self, deleted: list[str]) -> None:
        self._deleted = deleted

    def has_collection(self, name: str) -> bool:
        return True

    def drop_collection(self, name: str) -> None:
        self._deleted.append(name)


def _seed_store_allocation(
    run_dir: Path,
    *,
    run_id: str,
    store_id: str,
    run_status: str = "completed",
) -> tuple[RunStore, MemoryStoreAllocation]:
    db_path = run_dir / "runtime" / "run_store.sqlite3"
    store = RunStore(db_path)
    store.register_run(
        run_id,
        "a" * 64,
        "b" * 64,
        "1",
        status=run_status,
    )
    scope = ScopeIdentity(org="org1", space="", user="u1", agent="", session="")
    alloc = MemoryStoreAllocation(
        schema_version=1,
        memory_store_id=store_id,
        run_id=run_id,
        sample_id=1,
        sample_attempt=1,
        purpose="canonical_history_build",
        method_fingerprint="a" * 64,
        created_at="2026-12-01T02:00:00+00:00",
        scope=scope,
        redis=RedisMemoryLocator(
            url_identity="redis://127.0.0.1:16483",
            database=0,
            scope_prefix=f"prefix:{store_id}:",
        ),
        elasticsearch=ElasticsearchMemoryLocator(
            endpoint_identity="http://127.0.0.1:19200",
            indexes=(f"es_{store_id}_a", f"es_{store_id}_b", f"es_{store_id}_c"),
        ),
        milvus=MilvusMemoryLocator(
            uri_identity="http://127.0.0.1:19539",
            collections=(
                f"milvus_{store_id}_a",
                f"milvus_{store_id}_b",
                f"milvus_{store_id}_c",
            ),
        ),
    )
    lifecycle = MemoryStoreLifecycle(store, ArtifactStore(run_dir / "artifacts"))
    lifecycle.ensure_allocation(alloc)
    return store, alloc


class DailyPruneTests(unittest.TestCase):
    def test_dry_run_and_apply_prunes_expired_backends_and_disk_preserving_reports(
        self,
    ) -> None:
        deleted_redis: list[str] = []
        deleted_es: list[str] = []
        deleted_milvus: list[str] = []

        @contextmanager
        def fake_backends(_alloc):
            yield SimpleNamespace(
                redis_client=_FakeRedis(deleted_redis),
                elasticsearch_client=_FakeES(deleted_es),
                milvus_client=_FakeMilvus(deleted_milvus),
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            # Expired date (8 days old relative to 2026-12-10 with keep_days=7)
            old_day = root / "2026-12-01"
            old_am = old_day / "agent_memory__baseline_top50"
            _write_valid_report(old_am)
            old_sid = "1" * 64
            _seed_store_allocation(old_am, run_id="run-old-1", store_id=old_sid)
            (old_am / "canonical-worker" / "query_eval").mkdir(parents=True)
            (old_am / "canonical-worker" / "query_eval" / "big.log").write_text(
                "x" * 2048, encoding="utf-8"
            )
            (old_am / "artifacts" / "canonical" / "history-builds").mkdir(parents=True)
            (
                old_am / "artifacts" / "canonical" / "history-builds" / "h1.json"
            ).write_text("y" * 4096, encoding="utf-8")

            old_comp = old_day / "resurface__default_top50"
            _write_valid_report(old_comp)
            (old_comp / "evidence-q1.json").write_text("z" * 1024, encoding="utf-8")
            (old_comp / "scores" / "q1").mkdir(parents=True)
            (old_comp / "scores" / "q1" / "result.json").write_text(
                "{}", encoding="utf-8"
            )

            old_frozen = old_day / "_frozen_selection_deadbeef_turn"
            old_frozen.mkdir(parents=True)
            (old_frozen / "mini8-selection-manifest.json").write_text(
                "{}", encoding="utf-8"
            )
            (old_day / "daily-summary.html").write_text("<html/>", encoding="utf-8")

            # Retained date (2 days old -> must remain completely untouched!)
            recent_day = root / "2026-12-08"
            recent_am = recent_day / "agent_memory__baseline_top50"
            _write_valid_report(recent_am)
            _seed_store_allocation(recent_am, run_id="run-new-1", store_id="2" * 64)
            (recent_am / "canonical-worker").mkdir(parents=True)
            (recent_am / "canonical-worker" / "keep.log").write_text(
                "keep", encoding="utf-8"
            )

            # 1. Dry-run plans cleanup without deleting anything
            plan = prune_reports_root(
                root,
                keep_days=7,
                apply=False,
                as_of="2026-12-10",
                backend_factory=fake_backends,
            )
            self.assertEqual(plan["mode"], "dry_run")
            self.assertEqual(plan["retained_dates"], ["2026-12-08"])
            self.assertEqual(plan["expired_dates"], ["2026-12-01"])
            self.assertEqual(plan["totals"]["stores_eligible"], 1)
            self.assertEqual(plan["totals"]["stores_deleted"], 0)
            self.assertGreater(plan["totals"]["reclaimed_bytes"], 7000)
            self.assertEqual(deleted_es, [])
            self.assertTrue((old_am / "canonical-worker").is_dir())
            self.assertTrue(old_frozen.is_dir())

            # 2. Apply deletes expired backend stores + heavy disk paths, keeps reports & recent day
            applied = prune_reports_root(
                root,
                keep_days=7,
                apply=True,
                as_of="2026-12-10",
                backend_factory=fake_backends,
            )
            self.assertEqual(applied["mode"], "apply")
            self.assertEqual(applied["errors"], [])
            self.assertEqual(applied["totals"]["stores_deleted"], 1)
            self.assertEqual(
                deleted_es,
                [f"es_{old_sid}_a", f"es_{old_sid}_b", f"es_{old_sid}_c"],
            )
            self.assertEqual(
                deleted_milvus,
                [
                    f"milvus_{old_sid}_a",
                    f"milvus_{old_sid}_b",
                    f"milvus_{old_sid}_c",
                ],
            )
            self.assertTrue(any(old_sid in k for k in deleted_redis))

            # Heavy subpaths & _frozen_selection removed, reports & manifest strictly preserved
            self.assertFalse((old_am / "canonical-worker").exists())
            self.assertFalse((old_am / "runtime").exists())
            self.assertFalse(
                (old_am / "artifacts" / "canonical" / "history-builds").exists()
            )
            self.assertTrue((old_am / "daily_eval_report.json").is_file())
            self.assertTrue((old_am / "daily_eval_report.html").is_file())
            self.assertTrue((old_am / "run-spec.json").is_file())
            self.assertTrue((old_am / PRUNED_MANIFEST_NAME).is_file())
            self.assertFalse((old_comp / "evidence-q1.json").exists())
            self.assertFalse((old_comp / "scores").exists())
            self.assertTrue((old_comp / "daily_eval_report.json").is_file())
            self.assertFalse(old_frozen.exists())
            self.assertTrue((old_day / "daily-summary.html").is_file())

            # Retained date untouched
            self.assertTrue((recent_am / "canonical-worker" / "keep.log").is_file())
            self.assertTrue((recent_am / "runtime" / "run_store.sqlite3").is_file())

            # 3. Re-running apply is cleanly idempotent
            again = prune_reports_root(
                root,
                keep_days=7,
                apply=True,
                as_of="2026-12-10",
                backend_factory=fake_backends,
            )
            self.assertEqual(again["totals"]["runs_pruned"], 0)
            self.assertEqual(again["totals"]["reclaimed_bytes"], 0)

    def test_fail_closed_guards_active_consumer_missing_report_backend_error_and_lock(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            old_day = root / "2026-12-01"
            recent_day = root / "2026-12-09"

            # Case A: expired run referenced by active consumer in recent RunStore -> must NOT delete store or runtime!
            shared_sid = "3" * 64
            old_shared = old_day / "agent_memory__shared"
            _write_valid_report(old_shared)
            _seed_store_allocation(old_shared, run_id="run-shared", store_id=shared_sid)
            recent_consumer = recent_day / "agent_memory__consumer"
            _write_valid_report(recent_consumer)
            consumer_store = RunStore(recent_consumer / "runtime" / "run_store.sqlite3")
            consumer_store.register_run(
                "run-consumer", "a" * 64, "b" * 64, "1", status="running"
            )
            consumer_store.add_memory_store_reference(
                shared_sid, "run-consumer", "readonly_reuse"
            )

            # Case B: expired run without valid report -> skipped, and blocks removing sibling _frozen_selection!
            old_unreported = old_day / "agent_memory__no_report"
            (old_unreported / "canonical-worker").mkdir(parents=True)
            (old_unreported / "canonical-worker" / "a.log").write_text(
                "keep", encoding="utf-8"
            )
            # Case B2: expired run with valid JSON/MD but missing HTML -> must also be skipped!
            old_partial_report = old_day / "agent_memory__missing_html"
            _write_valid_report(old_partial_report)
            (old_partial_report / "daily_eval_report.html").unlink()
            (old_partial_report / "canonical-worker").mkdir(parents=True)
            (old_partial_report / "canonical-worker" / "b.log").write_text(
                "keep", encoding="utf-8"
            )
            old_frozen = old_day / "_frozen_selection_12345678_turn"
            old_frozen.mkdir(parents=True)
            (old_frozen / "m.json").write_text("{}", encoding="utf-8")

            # Case C: backend deletion raises error -> must keep runtime/run_store.sqlite3 for retry!
            old_err = old_day / "agent_memory__backend_err"
            _write_valid_report(old_err)
            _seed_store_allocation(old_err, run_id="run-err", store_id="4" * 64)

            @contextmanager
            def failing_backends(_alloc):
                raise RuntimeError("backend unreachable")
                yield  # pragma: no cover

            res = prune_reports_root(
                root,
                keep_days=7,
                apply=True,
                as_of="2026-12-10",
                backend_factory=failing_backends,
            )
            self.assertEqual(res["totals"]["stores_skipped_active"], 1)
            self.assertEqual(res["totals"]["stores_failed"], 1)
            self.assertEqual(res["totals"]["runs_skipped"], 2)
            self.assertTrue((old_shared / "runtime" / "run_store.sqlite3").is_file())
            self.assertTrue((old_err / "runtime" / "run_store.sqlite3").is_file())
            self.assertTrue((old_unreported / "canonical-worker" / "a.log").is_file())
            self.assertTrue(
                (old_partial_report / "canonical-worker" / "b.log").is_file()
            )
            self.assertTrue(old_frozen.is_dir())

            # Case D: --skip-backend keeps runtime/run_store.sqlite3 when DB exists
            skip_res = prune_reports_root(
                root,
                keep_days=7,
                apply=True,
                as_of="2026-12-10",
                skip_backend=True,
            )
            self.assertEqual(skip_res["errors"], [])
            self.assertTrue((old_err / "runtime" / "run_store.sqlite3").is_file())

            # Case E: active .daily-suite.lock blocks apply cleanly
            lock_path = root / ".daily-suite.lock"
            with lock_path.open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(SystemExit) as ctx:
                    prune_reports_root(
                        root, keep_days=7, apply=True, as_of="2026-12-10"
                    )
                self.assertIn("already active", str(ctx.exception))

            # Case F: CLI dry-run works and rejects keep_days < 1 with exit code 2
            self.assertEqual(
                runner_main(
                    [
                        "prune",
                        "--keep-days",
                        "7",
                        "--reports-root",
                        str(root),
                        "--as-of",
                        "2026-12-10",
                    ]
                ),
                0,
            )
            self.assertEqual(
                runner_main(["prune", "--keep-days", "0", "--reports-root", str(root)]),
                2,
            )


if __name__ == "__main__":
    unittest.main()
