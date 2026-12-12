"""Strict HTTP client for the mem-eval-sut-v1 protocol."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeGuard, TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from mem_eval.common.contracts.sut import (
    PROTOCOL,
    AddRequest,
    BuildState,
    EvidenceItem,
    IngestReceipt,
    ProvenanceStatus,
    SearchRequest,
    SearchResult,
    StoreStatus,
    SUTScope,
)
from mem_eval.common.contracts.sut_observation import SUTObservation
from mem_eval.sut.observer import snapshot_value

_T = TypeVar("_T")


class SUTHTTPError(RuntimeError):
    """Protocol or transport failure raised by ``HTTPMemorySUT``."""

    def __init__(self, method: str, path: str, status: int, detail: str) -> None:
        super().__init__(f"{method} {path} failed with HTTP {status}: {detail}")
        self.status = status


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _required_bool(payload: Mapping[str, Any], name: str) -> bool:
    value = payload[name]
    if not isinstance(value, bool):
        raise SUTHTTPError("POST", "response", 200, f"{name} must be boolean")
    return value


def _optional_bool(payload: Mapping[str, Any], name: str) -> bool | None:
    value = payload.get(name)
    if value is not None and not isinstance(value, bool):
        raise SUTHTTPError("POST", "response", 200, f"{name} must be boolean or null")
    return value


def _required_nonnegative_int(payload: Mapping[str, Any], name: str) -> int:
    value = payload.get(name)
    if not _is_strict_int(value) or value < 0:
        raise SUTHTTPError("POST", "response", 200, f"{name} must be a non-negative integer")
    return int(value)


def _required_nonnegative_float(payload: Mapping[str, Any], name: str) -> float:
    value = payload.get(name)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise SUTHTTPError("POST", "response", 200, f"{name} must be a finite non-negative number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise SUTHTTPError("POST", "response", 200, f"{name} must be a finite non-negative number")
    return number


def _scope_payload(scope: SUTScope) -> dict[str, Any]:
    return dict(snapshot_value(scope))


def _status_from_payload(payload: Mapping[str, Any]) -> StoreStatus:
    return StoreStatus(
        store_id=str(payload["store_id"]),
        input_closed=_required_bool(payload, "input_closed"),
        accepted_events=_required_nonnegative_int(payload, "accepted_events"),
        completed_operations=_required_nonnegative_int(payload, "completed_operations"),
        pending_tasks=_required_nonnegative_int(payload, "pending_tasks"),
        running_tasks=_required_nonnegative_int(payload, "running_tasks"),
        failed_tasks=_required_nonnegative_int(payload, "failed_tasks"),
        build_state=BuildState(str(payload["build_state"])),
        completion_semantics=str(payload["completion_semantics"]),
        degraded=_required_bool(payload, "degraded"),
        observation_complete=_required_bool(payload, "observation_complete"),
        observation_watermark=_required_nonnegative_int(payload, "observation_watermark"),
        manifest_sha256=payload.get("manifest_sha256"),
    )


def _receipt_from_payload(payload: Mapping[str, Any]) -> IngestReceipt:
    return IngestReceipt(
        request_id=str(payload["request_id"]),
        event_id=str(payload["event_id"]),
        payload_sha256=str(payload["payload_sha256"]),
        accepted=_required_bool(payload, "accepted"),
        operation_id=str(payload["operation_id"]),
        state=str(payload["state"]),
        native_ids=tuple(str(item) for item in payload.get("native_ids", ())),
    )


def _search_from_payload(
    payload: Mapping[str, Any],
    *,
    expected_top_n: int | None = None,
) -> SearchResult:
    requested_top_n = _required_nonnegative_int(payload, "requested_top_n")
    if expected_top_n is not None and requested_top_n != expected_top_n:
        raise SUTHTTPError(
            "POST",
            "/v1/memories/search",
            200,
            f"response requested_top_n {requested_top_n} differs from request {expected_top_n}",
        )
    rows = payload.get("items")
    if not isinstance(rows, list):
        raise SUTHTTPError("POST", "/v1/memories/search", 200, "items must be a list")
    returned_count = _required_nonnegative_int(payload, "returned_count")
    if returned_count != len(rows):
        raise SUTHTTPError("POST", "/v1/memories/search", 200, "returned_count must match items")
    if returned_count > requested_top_n:
        raise SUTHTTPError(
            "POST",
            "/v1/memories/search",
            200,
            "response returned more items than requested",
        )
    shortfall_reason = payload.get("shortfall_reason")
    if returned_count < requested_top_n and (
        not isinstance(shortfall_reason, str) or not shortfall_reason.strip()
    ):
        raise SUTHTTPError(
            "POST",
            "/v1/memories/search",
            200,
            "shortfall_reason is required when returned_count is below requested_top_n",
        )
    items = tuple(
        EvidenceItem(
            native_id=str(row["native_id"]),
            content=str(row["content"]),
            score=None if row.get("score") is None else float(row["score"]),
            source_event_ids=tuple(str(item) for item in row.get("source_event_ids", ())),
            source_session_ids=tuple(str(item) for item in row.get("source_session_ids", ())),
            provenance_status=ProvenanceStatus(str(row["provenance_status"])),
        )
        for row in rows
    )
    return SearchResult(
        requested_top_n=requested_top_n,
        returned_count=returned_count,
        native_returned_count=_required_nonnegative_int(payload, "native_returned_count"),
        items=items,
        shortfall_reason=shortfall_reason,
        degraded=_optional_bool(payload, "degraded"),
        retrieval_wall_ms=_required_nonnegative_float(payload, "retrieval_wall_ms"),
        observation_watermark=_required_nonnegative_int(payload, "observation_watermark"),
        mutation_revision=_required_nonnegative_int(payload, "mutation_revision"),
        raw_response=payload.get("raw_response", {}),
    )


def _observation_from_payload(payload: Mapping[str, Any]) -> SUTObservation:
    def optional_text(name: str) -> str | None:
        value = payload.get(name)
        if value is not None and not isinstance(value, str):
            raise SUTHTTPError(
                "POST",
                "/v1/observations/read",
                200,
                f"{name} must be a string or null",
            )
        return value

    usage = payload.get("usage", {})
    metadata = payload.get("metadata", {})
    if not isinstance(usage, Mapping) or not isinstance(metadata, Mapping):
        raise SUTHTTPError(
            "POST",
            "/v1/observations/read",
            200,
            "observation usage and metadata must be objects",
        )
    return SUTObservation(
        observation_id=str(payload["observation_id"]),
        sequence=_required_nonnegative_int(payload, "sequence"),
        observed_at=str(payload["observed_at"]),
        run_id=str(payload["run_id"]),
        sut_kind=str(payload["sut_kind"]),
        history_id=str(payload["history_id"]),
        store_id=str(payload["store_id"]),
        store_attempt=_required_nonnegative_int(payload, "store_attempt"),
        stage_execution_id=str(payload["stage_execution_id"]),
        operation_id=str(payload["operation_id"]),
        task_id=str(payload["task_id"]),
        parent_task_id=optional_text("parent_task_id"),
        span_id=str(payload["span_id"]),
        parent_span_id=optional_text("parent_span_id"),
        query_id=optional_text("query_id"),
        retrieval_execution_id=optional_text("retrieval_execution_id"),
        trigger_phase=str(payload["trigger_phase"]),
        work_kind=str(payload["work_kind"]),
        state=str(payload["state"]),
        duration_ms=(
            None
            if payload.get("duration_ms") is None
            else _required_nonnegative_float(payload, "duration_ms")
        ),
        clock_domain=str(payload["clock_domain"]),
        usage_status=str(payload["usage_status"]),
        usage=dict(usage),
        metadata=dict(metadata),
    )


def _parse_response(
    payload: Mapping[str, Any],
    path: str,
    parser: Callable[[Mapping[str, Any]], _T],
) -> _T:
    try:
        return parser(payload)
    except (KeyError, TypeError, ValueError) as error:
        raise SUTHTTPError(
            "POST",
            path,
            200,
            f"invalid response contract: {type(error).__name__}: {error}",
        ) from error


class HTTPMemorySUT:
    """Strict ``mem-eval-sut-v1`` HTTP client implementing ``MemorySUT``."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        timeout_seconds: float = 300.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        if not self.base_url or timeout_seconds <= 0:
            raise ValueError("HTTPMemorySUT requires a URL and positive timeout")
        self.timeout_seconds = float(timeout_seconds)
        self.headers = {"Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def _request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(self.base_url + path, data=body, headers=self.headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise SUTHTTPError(method, path, error.code, detail) from error
        except (URLError, TimeoutError) as error:
            raise SUTHTTPError(method, path, 0, str(error)) from error
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as error:
            raise SUTHTTPError(method, path, 200, "invalid JSON response") from error
        if not isinstance(decoded, Mapping) or decoded.get("protocol") != PROTOCOL:
            raise SUTHTTPError(method, path, 200, "invalid protocol envelope")
        if decoded.get("error"):
            raise SUTHTTPError(
                method,
                path,
                int(decoded.get("status", 500)),
                str(decoded["error"]),
            )
        result = decoded.get("result")
        if not isinstance(result, Mapping):
            raise SUTHTTPError(method, path, 200, "missing result object")
        return result

    def create(self, scope: SUTScope) -> StoreStatus:
        return _parse_response(
            self._request(
                "POST",
                "/v1/stores/create",
                {"protocol": PROTOCOL, "scope": _scope_payload(scope)},
            ),
            "/v1/stores/create",
            _status_from_payload,
        )

    def describe(self) -> Mapping[str, Any]:
        return self._request("POST", "/v1/identity", {"protocol": PROTOCOL})

    def add(self, request: AddRequest) -> IngestReceipt:
        payload = {
            "protocol": PROTOCOL,
            "scope": _scope_payload(request.scope),
            "request_id": request.request_id,
            "history_payload_sha256": request.history_payload_sha256,
            "event": snapshot_value(request.event),
        }
        receipt = _parse_response(
            self._request("POST", "/v1/memories/add", payload),
            "/v1/memories/add",
            _receipt_from_payload,
        )
        if (receipt.request_id, receipt.event_id, receipt.payload_sha256) != (
            request.request_id,
            request.event.event_id,
            request.history_payload_sha256,
        ):
            raise SUTHTTPError(
                "POST",
                "/v1/memories/add",
                200,
                "Add receipt does not match input identity",
            )
        return receipt

    def seal(self, store_id: str) -> StoreStatus:
        return _parse_response(
            self._request(
                "POST",
                "/v1/stores/seal",
                {"protocol": PROTOCOL, "store_id": store_id},
            ),
            "/v1/stores/seal",
            _status_from_payload,
        )

    def status(self, store_id: str) -> StoreStatus:
        return _parse_response(
            self._request(
                "POST",
                "/v1/stores/status",
                {"protocol": PROTOCOL, "store_id": store_id},
            ),
            "/v1/stores/status",
            _status_from_payload,
        )

    def search(self, request: SearchRequest) -> SearchResult:
        payload = {
            "protocol": PROTOCOL,
            "store_id": request.store_id,
            "query_id": request.query_id,
            "retrieval_execution_id": request.retrieval_execution_id,
            "question": request.question,
            "question_time_ms": request.question_time_ms,
            "top_n": request.top_n,
        }
        return _parse_response(
            self._request("POST", "/v1/memories/search", payload),
            "/v1/memories/search",
            lambda result: _search_from_payload(result, expected_top_n=request.top_n),
        )

    def observations(
        self,
        store_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> Sequence[SUTObservation]:
        result = self._request(
            "POST",
            "/v1/observations/read",
            {
                "protocol": PROTOCOL,
                "store_id": store_id,
                "after_sequence": after_sequence,
                "limit": limit,
            },
        )
        rows = result.get("observations", ())
        if not isinstance(rows, list):
            raise SUTHTTPError("POST", "/v1/observations/read", 200, "observations must be a list")
        parsed: list[SUTObservation] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise SUTHTTPError(
                    "POST", "/v1/observations/read", 200, "each observation must be an object"
                )
            parsed.append(_parse_response(row, "/v1/observations/read", _observation_from_payload))
        return tuple(parsed)

    def read_observations(
        self,
        store_id: str,
        *,
        watermark: int,
        after_sequence: int = 0,
    ) -> Sequence[SUTObservation]:
        rows: list[SUTObservation] = []
        cursor = after_sequence
        while cursor < watermark:
            page = self.observations(store_id, after_sequence=cursor)
            if not page or any(item.sequence <= cursor for item in page):
                raise SUTHTTPError(
                    "POST",
                    "/v1/observations/read",
                    200,
                    "observation watermark is incomplete",
                )
            if any(
                left.sequence >= right.sequence for left, right in zip(page, page[1:], strict=False)
            ):
                raise SUTHTTPError(
                    "POST",
                    "/v1/observations/read",
                    200,
                    "observation sequence is unordered",
                )
            rows.extend(item for item in page if item.sequence <= watermark)
            cursor = page[-1].sequence
        if watermark > after_sequence and (not rows or rows[-1].sequence != watermark):
            raise SUTHTTPError(
                "POST", "/v1/observations/read", 200, "observation watermark differs"
            )
        return tuple(rows)

    def delete(self, store_id: str) -> None:
        self._request(
            "POST",
            "/v1/stores/delete",
            {"protocol": PROTOCOL, "store_id": store_id},
        )

    @staticmethod
    def close() -> None:
        return None


__all__ = ["HTTPMemorySUT", "SUTHTTPError"]
