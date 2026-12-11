"""Integration tests for evalctl run, doctor, and memory-store commands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

from mem_eval.engine.lifecycle import (
    AllocationEnvironmentSpec,
    MemoryStoreLifecycle,
    SealStoreRequest,
    StoreBackendClients,
    allocation_from_environment,
)
from mem_eval.engine.stage_executor import StageExecutionRequest, StageExecutor
from mem_eval.engine.stage_graph import longmemeval_stage_graph
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore

ROOT = Path(__file__).resolve().parents[4]


class _Redis:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix

    def scan_iter(self, match: str, count: int) -> Iterator[str]:
        _ = (match, count)
        return iter([f"{self.prefix}1", f"{self.prefix}2", "sibling:key"])

    @staticmethod
    def memory_usage(key: str) -> int:
        _ = key
        return 12


class _Indices:
    @staticmethod
    def stats(index: str) -> dict[str, object]:
        _ = index
        return {
            "_all": {
                "total": {
                    "docs": {"count": 4},
                    "store": {"size_in_bytes": 64},
                }
            }
        }


class _Elasticsearch:
    indices = _Indices()


class _Milvus:
    @staticmethod
    def get_collection_stats(collection_name: str) -> dict[str, int]:
        _ = collection_name
        return {"row_count": 2}


class EvalctlResourceTests(unittest.TestCase):
    """Verify evalctl CLI operations over RunStore, ArtifactStore, and memory stores."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.result_root = self.root / "result"
        self.run_store_path = self.result_root / "runtime" / "run_store.sqlite3"
        self.artifact_root = self.result_root / "artifacts"
        self.store = RunStore(self.run_store_path)
        self.store.register_run("run-1", "a" * 64, "deploy", "1")
        self.artifacts = ArtifactStore(self.artifact_root)
        self.output = self.root / "sample-output"
        self.aof_root = self.root / "redis-aof"
        self.aof_root.mkdir()
        (self.aof_root / "appendonly.aof").write_bytes(b"aof")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def evalctl(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "REDIS_DATA_DIR": str(self.aof_root),
        }
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_eval.engine.workers.evalctl_commands",
                *arguments,
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def _create_pending_sample(self) -> None:
        self.store.register_task(
            "task-1",
            "run-1",
            7,
            1,
            kind="longmemeval.sample",
            payload_sha256="b" * 64,
            status="pending_verification",
        )
        request = StageExecutionRequest(
            graph=longmemeval_stage_graph((10,)),
            stage_name="sample.finalize",
            run_id="run-1",
            sample_id=7,
            sample_attempt=1,
            input_sha256="c" * 64,
        )
        StageExecutor(self.store, self.artifacts, "worker-1").execute(
            request,
            lambda: {
                "dataset": "longmemeval",
                "n_queries": 1,
                "metrics": [],
                "per_case": [],
                "config_summary": {},
                "qa_records": [],
            },
        )

    def test_run_status_export_accept_verify_and_doctor(self) -> None:
        self._create_pending_sample()
        common = (
            "--run-store",
            str(self.run_store_path),
            "--artifact-root",
            str(self.artifact_root),
            "--run-id",
            "run-1",
        )

        status = self.evalctl(
            "run",
            "status",
            "--run-store",
            str(self.run_store_path),
            "--run-id",
            "run-1",
            "--sample-id",
            "7",
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(
            json.loads(status.stdout)["tasks"][0]["status"],
            "pending_verification",
        )

        pending = self.evalctl(
            "run",
            "export-sample",
            *common,
            "--sample-id",
            "7",
            "--output-dir",
            str(self.output),
        )
        self.assertEqual(pending.returncode, 12, pending.stderr)

        accepted = self.evalctl(
            "run",
            "accept-sample",
            *common,
            "--sample-id",
            "7",
            "--sample-attempt",
            "1",
            "--output-dir",
            str(self.output),
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertTrue((self.output / "COMPLETE").is_file())

        exported = self.evalctl(
            "run",
            "export-sample",
            *common,
            "--sample-id",
            "7",
            "--output-dir",
            str(self.output),
        )
        self.assertEqual(exported.returncode, 0, exported.stderr)

        expected = self.root / "samples.txt"
        expected.write_text("7\n", encoding="utf-8")
        verified = self.evalctl(
            "run",
            "verify",
            *common,
            "--expected-samples",
            str(expected),
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertTrue(json.loads(verified.stdout)["ok"])

        doctor = self.evalctl("doctor", *common)
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertEqual(json.loads(doctor.stdout)["issues"], [])

        changed = self.evalctl(
            "run",
            "set-status",
            "--run-store",
            str(self.run_store_path),
            "--run-id",
            "run-1",
            "--status",
            "completed",
        )
        self.assertEqual(changed.returncode, 0, changed.stderr)

    def test_memory_store_inventory_cli_reports_measured_and_incomplete(self) -> None:
        environment = {
            "REDIS_URL": "redis://127.0.0.1:6379/0",
            "ES_URL": "http://127.0.0.1:9200",
            "ES_FULLTEXT_INDEX": "i2",
            "ES_FULLTEXT_INDEX_L0": "i0",
            "ES_FULLTEXT_INDEX_L1": "i1",
            "MEM_EVAL_MILVUS_URI": "http://127.0.0.1:19530",
            "MEM_EVAL_MILVUS_COLLECTION": "c2",
            "MEM_EVAL_MILVUS_COLLECTION_L0": "c0",
            "MEM_EVAL_MILVUS_COLLECTION_L1": "c1",
        }
        previous = {key: os.environ.get(key) for key in environment}
        try:
            os.environ.update(environment)
            scope = SimpleNamespace(org="org", space="", user="q", agent="", session="")
            sealed = allocation_from_environment(
                AllocationEnvironmentSpec(
                    run_id="run-1",
                    sample_id=7,
                    sample_attempt=1,
                    scope=scope,
                    method_fingerprint="a" * 64,
                )
            )
            incomplete = allocation_from_environment(
                AllocationEnvironmentSpec(
                    run_id="run-1",
                    sample_id=8,
                    sample_attempt=1,
                    scope=scope,
                    method_fingerprint="a" * 64,
                )
            )
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        lifecycle = MemoryStoreLifecycle(self.store, self.artifacts)
        lifecycle.ensure_allocation(sealed)
        lifecycle.ensure_allocation(incomplete)
        lifecycle.seal(
            sealed,
            SealStoreRequest(
                sut_commit="b" * 40,
                adapter_contract_version="1",
                unit_ids=("u1", "u2"),
                unit_contents=("one", "two"),
                index_manifest={"indexes": ["i0", "i1", "i2"]},
                clients=StoreBackendClients(
                    redis_client=_Redis(sealed.redis.scope_prefix),
                    elasticsearch_client=_Elasticsearch(),
                    milvus_client=_Milvus(),
                ),
            ),
        )
        self.store.set_run_status("run-1", "completed")

        listed = self.evalctl(
            "memory-stores",
            "list",
            "--root",
            str(self.result_root),
        )
        self.assertEqual(listed.returncode, 0, listed.stderr)
        payload = json.loads(listed.stdout)
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["statuses"]["included"], 1)
        self.assertEqual(payload["statuses"]["incomplete"], 1)
        self.assertEqual(payload["redis_aof"]["storage_bytes"], 3)


if __name__ == "__main__":
    unittest.main()
