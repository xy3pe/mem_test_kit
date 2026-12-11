"""Integration tests for the ``mem-eval-sut-v1`` HTTP client, server, auth, and factory."""

from __future__ import annotations

import tempfile
import threading
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mem_eval.common.contracts.benchmark import HistoryEvent
from mem_eval.common.contracts.sut import (
    AddRequest,
    BuildState,
    EvidenceItem,
    IngestReceipt,
    ProvenanceStatus,
    SearchRequest,
    SearchResult,
    StoreStatus,
    SUTScope,
    SUTSpec,
)
from mem_eval.sut.factory import build_memory_sut
from mem_eval.sut.http_client import HTTPMemorySUT, SUTHTTPError
from mem_eval.sut.http_service import make_server
from mem_eval.sut.observer import snapshot_value
from mem_eval.sut.service_backend import NativeSUTBackend, NativeSUTConfig

STORE_ID = "a" * 64


@dataclass(frozen=True)
class _RuntimeConfig:
    spec: SUTSpec
    base_url: str
    timeout_seconds: float = 30.0
    _token: str = ""

    def token(self) -> str:
        return self._token


class FakeSUT:
    def __init__(self) -> None:
        self.added: list[AddRequest] = []
        self.spec = SUTSpec(
            kind="mnemotree",
            repository="https://example.invalid/mnemotree",
            commit="0123456",
            semantic_config_sha256="b" * 64,
        )

    def describe(self) -> dict[str, Any]:
        return {"spec": snapshot_value(self.spec)}

    def create(self, scope: SUTScope) -> StoreStatus:
        return self.status(scope.store_id)

    def add(self, request: AddRequest) -> IngestReceipt:
        self.added.append(request)
        return IngestReceipt(
            request_id=request.request_id,
            event_id=request.event.event_id,
            payload_sha256=request.history_payload_sha256,
            accepted=True,
            operation_id="op-1",
            state="completed",
            native_ids=("native-1",),
        )

    def seal(self, store_id: str) -> StoreStatus:
        return self.status(store_id)

    def status(self, store_id: str) -> StoreStatus:
        return StoreStatus(
            store_id=store_id,
            input_closed=True,
            accepted_events=len(self.added),
            completed_operations=len(self.added),
            pending_tasks=0,
            running_tasks=0,
            failed_tasks=0,
            build_state=BuildState.COMPLETED,
            completion_semantics="fake_sync",
            degraded=False,
            observation_complete=True,
            observation_watermark=1,
        )

    @staticmethod
    def search(request: SearchRequest) -> SearchResult:
        items = tuple(
            EvidenceItem(
                native_id=f"native-{index}",
                content=f"memory-{index}",
                score=None,
                source_event_ids=("e1",),
                source_session_ids=("s1",),
                provenance_status=ProvenanceStatus.SUPPORTED,
            )
            for index in range(request.top_n)
        )
        return SearchResult(
            requested_top_n=request.top_n,
            returned_count=len(items),
            native_returned_count=len(items),
            items=items,
            shortfall_reason=None,
            degraded=False,
            retrieval_wall_ms=1.0,
            observation_watermark=2,
            mutation_revision=0,
        )

    @staticmethod
    def observations(
        store_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> tuple[Any, ...]:
        del store_id, after_sequence, limit
        return ()

    @staticmethod
    def delete(store_id: str) -> None:
        del store_id

    @staticmethod
    def close() -> None:
        return None


class _MinimalEngine:
    def __init__(self, *args: object) -> None:
        del args

    @staticmethod
    def close() -> None:
        return None


class HTTPContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = FakeSUT()
        self.server = make_server(self.backend)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
        self.client = HTTPMemorySUT(self.endpoint)
        self.scope = SUTScope(
            run_id="run",
            history_id="h1",
            store_id=STORE_ID,
            store_attempt=1,
            method_fingerprint="b" * 64,
            deployment_id="deploy",
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_round_trips_same_add_and_real_top_n(self) -> None:
        event = HistoryEvent("e1", "t1", "s1", "user", "original")
        receipt = self.client.add(AddRequest(self.scope, "req-1", event, "c" * 64))
        self.assertEqual(receipt.event_id, "e1")
        result = self.client.search(SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 200))
        self.assertEqual(result.requested_top_n, 200)
        self.assertEqual(result.returned_count, 200)

    def test_factory_verifies_remote_identity_spec(self) -> None:
        built = build_memory_sut(_RuntimeConfig(spec=self.backend.spec, base_url=self.endpoint))
        self.assertEqual(built.describe()["spec"]["kind"], "mnemotree")
        wrong_spec = replace(self.backend.spec, commit="abcdef9")
        with self.assertRaisesRegex(ValueError, "differs from frozen SUT config"):
            build_memory_sut(_RuntimeConfig(spec=wrong_spec, base_url=self.endpoint))

    def test_rejects_response_for_a_different_top_n(self) -> None:
        request = SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 200)
        payload = snapshot_value(FakeSUT().search(replace(request, top_n=10)))
        with (
            patch.object(self.client, "_request", return_value=payload),
            self.assertRaisesRegex(SUTHTTPError, "requested_top_n"),
        ):
            self.client.search(request)

    def test_rejects_undocumented_shortfall(self) -> None:
        request = SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 20)
        payload = snapshot_value(FakeSUT().search(replace(request, top_n=10)))
        payload["requested_top_n"] = 20
        payload["shortfall_reason"] = None
        with (
            patch.object(self.client, "_request", return_value=payload),
            self.assertRaisesRegex(SUTHTTPError, "shortfall_reason"),
        ):
            self.client.search(request)

    def test_rejects_non_boolean_store_status(self) -> None:
        payload = snapshot_value(self.backend.status(STORE_ID))
        payload["input_closed"] = "false"
        with (
            patch.object(self.client, "_request", return_value=payload),
            self.assertRaisesRegex(SUTHTTPError, "input_closed"),
        ):
            self.client.status(STORE_ID)

    def test_native_validation_errors_do_not_expose_provider_details(self) -> None:
        with (
            patch.object(
                self.backend,
                "search",
                side_effect=ValueError("provider-secret fixture-input"),
            ),
            self.assertRaises(SUTHTTPError) as failure,
        ):
            self.client.search(SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 100))
        self.assertNotIn("provider-secret", str(failure.exception))
        self.assertNotIn("fixture-input", str(failure.exception))

    def test_http_auth_and_complete_observation_pagination(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                "mem_eval.sut.service_backend.NATIVE_ENGINES", {"mnemotree": _MinimalEngine}
            ),
        ):
            root = Path(tmp)
            native = NativeSUTBackend(
                NativeSUTConfig(
                    kind="mnemotree",
                    source_root=root,
                    root=root,
                    embedding_url="http://fixture",
                    embedding_token="local",
                    verify=False,
                )
            )
            native.create(self.scope)
            # pylint: disable=protected-access
            for index in range(1005):
                with native._operation(self.scope.store_id, f"op{index}", "build"):
                    pass
            auth_server = make_server(native, token="fixture-secret")
            auth_thread = threading.Thread(target=auth_server.serve_forever, daemon=True)
            auth_thread.start()
            try:
                endpoint = f"http://127.0.0.1:{auth_server.server_port}"
                with self.assertRaises(SUTHTTPError):
                    HTTPMemorySUT(endpoint).describe()
                client = HTTPMemorySUT(endpoint, token="fixture-secret")
                watermark = native.journal.watermark(self.scope.store_id)
                rows = client.read_observations(self.scope.store_id, watermark=watermark)
                self.assertEqual(len(rows), 1005)
                self.assertEqual(rows[-1].sequence, watermark)
                with self.assertRaisesRegex(SUTHTTPError, "incomplete"):
                    client.read_observations(self.scope.store_id, watermark=watermark + 1)
            finally:
                auth_server.shutdown()
                auth_server.server_close()
                auth_thread.join(timeout=5)
                native.close()


if __name__ == "__main__":
    unittest.main()
