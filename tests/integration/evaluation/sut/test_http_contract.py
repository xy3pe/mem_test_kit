import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from template.evaluation.contracts.benchmark import HistoryEvent
from template.evaluation.contracts.sut import (
    AddRequest,
    BuildState,
    EvidenceItem,
    IngestReceipt,
    ProvenanceStatus,
    SUTScope,
    SearchRequest,
    SearchResult,
    StoreStatus,
)
from template.evaluation.sut.http_client import HTTPMemorySUT, SUTHTTPError
from template.evaluation.sut.http_service import make_server
from template.evaluation.sut.observer import snapshot_value


STORE_ID = "a" * 64


class FakeSUT:
    def __init__(self):
        self.added = []

    def create(self, scope):
        return self.status(scope.store_id)

    def add(self, request):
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

    def seal(self, store_id):
        return self.status(store_id)

    def status(self, store_id):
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

    def search(self, request):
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

    def observations(self, store_id, *, after_sequence=0, limit=1000):
        return ()

    def delete(self, store_id):
        return None

    def close(self):
        return None


class HTTPContractTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeSUT()
        self.server = make_server(self.backend)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = HTTPMemorySUT(f"http://127.0.0.1:{self.server.server_port}")
        self.scope = SUTScope(
            run_id="run",
            history_id="h1",
            store_id=STORE_ID,
            store_attempt=1,
            method_fingerprint="b" * 64,
            deployment_id="deploy",
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_round_trips_same_add_and_real_top_n(self):
        event = HistoryEvent("e1", "t1", "s1", "user", "original")
        receipt = self.client.add(AddRequest(self.scope, "req-1", event, "c" * 64))
        self.assertEqual(receipt.event_id, "e1")
        result = self.client.search(
            SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 200)
        )
        self.assertEqual(result.requested_top_n, 200)
        self.assertEqual(result.returned_count, 200)

    def test_rejects_response_for_a_different_top_n(self):
        request = SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 200)
        payload = snapshot_value(
            FakeSUT().search(replace(request, top_n=10))
        )
        with patch.object(self.client, "_request", return_value=payload):
            with self.assertRaisesRegex(SUTHTTPError, "requested_top_n"):
                self.client.search(request)

    def test_rejects_undocumented_shortfall(self):
        request = SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 20)
        payload = snapshot_value(
            FakeSUT().search(replace(request, top_n=10))
        )
        payload["requested_top_n"] = 20
        payload["shortfall_reason"] = None
        with patch.object(self.client, "_request", return_value=payload):
            with self.assertRaisesRegex(SUTHTTPError, "shortfall_reason"):
                self.client.search(request)

    def test_rejects_non_boolean_store_status(self):
        payload = snapshot_value(self.backend.status(STORE_ID))
        payload["input_closed"] = "false"
        with patch.object(self.client, "_request", return_value=payload):
            with self.assertRaisesRegex(SUTHTTPError, "input_closed"):
                self.client.status(STORE_ID)

    def test_native_validation_errors_do_not_expose_provider_details(self):
        with patch.object(self.backend, "search", side_effect=ValueError("provider-secret fixture-input")):
            with self.assertRaises(SUTHTTPError) as failure:
                self.client.search(SearchRequest(STORE_ID, "q1", "retrieval-1", "question", 100))
        self.assertNotIn("provider-secret", str(failure.exception))
        self.assertNotIn("fixture-input", str(failure.exception))


if __name__ == "__main__":
    unittest.main()
