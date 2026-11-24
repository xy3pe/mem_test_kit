"""Minimal MemOS HTTP adapter for LoCoMo ingestion and retrieval."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
ACTIVE_STATUSES = frozenset({"waiting", "in_progress"})
VALID_STATUSES = TERMINAL_STATUSES | ACTIVE_STATUSES


class MemOSAPIError(RuntimeError):
    """Base error for a failed MemOS API contract."""


class MemOSHTTPError(MemOSAPIError):
    """Non-success HTTP response from MemOS."""

    def __init__(self, method: str, url: str, status: int, reason: str) -> None:
        super().__init__(f"{method} {url} failed with HTTP {status}: {reason}")
        self.status = status


class MemOSResponseError(MemOSAPIError):
    """HTTP response did not match the MemOS product API contract."""


@dataclass(frozen=True)
class SchedulerTask:
    task_id: str
    status: str


@dataclass(frozen=True)
class SchedulerWaitResult:
    user_id: str
    tasks: tuple[SchedulerTask, ...]
    waited_seconds: float


class UrllibJSONTransport:
    """Small JSON transport with no hidden retries."""

    def request_json(
        self,
        method: str,
        url: str,
        *,
        payload: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 300.0,
    ) -> object:
        body = None
        request_headers = dict(headers or {})
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            url,
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            raise MemOSHTTPError(
                method, url, error.code, error.reason or "HTTP error"
            ) from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise MemOSAPIError(f"{method} {url} failed: {error}") from error
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise MemOSResponseError(
                f"{method} {url} returned invalid JSON with HTTP {status}"
            ) from error
        if not isinstance(decoded, dict):
            raise MemOSResponseError(
                f"{method} {url} returned a non-object JSON response"
            )
        return decoded


class MemOSAPI:
    """Call the fixed MemOS product endpoints used by the official LoCoMo client."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        timeout_seconds: float = 300.0,
        transport: Any | None = None,
    ) -> None:
        normalized = base_url.rstrip("/")
        if not normalized:
            raise ValueError("base_url must not be empty")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._base_url = normalized
        self._timeout_seconds = float(timeout_seconds)
        self._transport = transport or UrllibJSONTransport()
        self._headers = {"Content-Type": "application/json"}
        key = api_key.strip()
        if key:
            self._headers["Authorization"] = key

    def add(
        self,
        messages: Sequence[Mapping[str, object]],
        user_id: str,
        session_id: str,
        *,
        batch_size: int = 9999,
        info: Mapping[str, object] | None = None,
        tags: Sequence[str] | None = None,
    ) -> list[object]:
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        added: list[object] = []
        for offset in range(0, len(messages), batch_size):
            payload = {
                "messages": [
                    dict(message)
                    for message in messages[offset : offset + batch_size]
                ],
                "user_id": user_id,
                "writable_cube_ids": [user_id],
                "session_id": session_id,
            }
            if info:
                payload["info"] = dict(info)
            if tags:
                payload["custom_tags"] = list(tags)
            response = self._request(
                "POST",
                "/product/add",
                payload=payload,
            )
            self._require_message(response, "Memory added successfully", "/product/add")
            data = response.get("data")
            if not isinstance(data, list):
                raise MemOSResponseError("/product/add response data must be a list")
            added.extend(data)
        return added

    def search(
        self,
        *,
        query: str,
        user_id: str,
        top_k: int = 20,
        mode: str = "fast",
        include_preference: bool = True,
        pref_top_k: int = 6,
    ) -> Mapping[str, object]:
        if top_k <= 0:
            raise ValueError("top_k must be positive")
        payload = {
            "query": query,
            "user_id": user_id,
            "readable_cube_ids": [user_id],
            "top_k": top_k,
            "mode": mode,
            "rerank": False,
            "include_preference": include_preference,
            "pref_top_k": pref_top_k,
        }
        response = self._request("POST", "/product/search", payload=payload)
        self._require_message(
            response, "Search completed successfully", "/product/search"
        )
        data = response.get("data")
        if not isinstance(data, Mapping):
            raise MemOSResponseError("/product/search response data must be an object")
        return data

    def scheduler_status(self, user_id: str) -> tuple[SchedulerTask, ...]:
        response = self._request(
            "GET",
            "/product/scheduler/status",
            query={"user_id": user_id},
        )
        return self._parse_tasks(response, user_id)

    def wait_for_scheduler(
        self,
        user_id: str,
        *,
        timeout_seconds: float,
        poll_interval_seconds: float = 0.5,
        max_wait_request_seconds: float = 300.0,
        minimum_tasks: int = 1,
        task_visibility_timeout_seconds: float = 30.0,
    ) -> SchedulerWaitResult:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        if max_wait_request_seconds <= 0:
            raise ValueError("max_wait_request_seconds must be positive")
        if minimum_tasks <= 0:
            raise ValueError("minimum_tasks must be positive")
        if task_visibility_timeout_seconds < 0:
            raise ValueError("task_visibility_timeout_seconds must be non-negative")

        started = time.monotonic()
        deadline = started + timeout_seconds
        visibility_deadline = started + task_visibility_timeout_seconds
        while True:
            tasks = self.scheduler_status(user_id)
            self._validate_task_history(user_id, tasks)

            if len(tasks) < minimum_tasks:
                now = time.monotonic()
                if now >= visibility_deadline:
                    self._raise_insufficient_history(
                        user_id,
                        tasks,
                        minimum_tasks,
                        task_visibility_timeout_seconds,
                    )
                if now >= deadline:
                    raise MemOSAPIError(
                        f"scheduler wait timed out for user {user_id!r} before "
                        f"{minimum_tasks} task records became visible"
                    )
                time.sleep(min(poll_interval_seconds, visibility_deadline - now))
                continue

            active = [task for task in tasks if task.status in ACTIVE_STATUSES]
            if not active:
                return SchedulerWaitResult(
                    user_id=user_id,
                    tasks=tasks,
                    waited_seconds=round(time.monotonic() - started, 3),
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MemOSAPIError(
                    f"scheduler wait timed out for user {user_id!r} with "
                    f"{len(active)} active tasks"
                )

            wait_seconds = min(max_wait_request_seconds, remaining)
            response = self._request(
                "POST",
                "/product/scheduler/wait",
                query={
                    "user_name": user_id,
                    "timeout_seconds": wait_seconds,
                    "poll_interval": poll_interval_seconds,
                },
                timeout_seconds=wait_seconds + 30.0,
            )
            message = response.get("message")
            if message not in {"idle", "timeout"}:
                raise MemOSResponseError(
                    f"/product/scheduler/wait returned unexpected message {message!r}"
                )
            data = response.get("data")
            if isinstance(data, Mapping) and data.get("timed_out") is True:
                if time.monotonic() >= deadline:
                    raise MemOSAPIError(
                        f"scheduler wait timed out for user {user_id!r}"
                    )

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None = None,
        query: Mapping[str, object] | None = None,
        timeout_seconds: float | None = None,
    ) -> Mapping[str, object]:
        url = f"{self._base_url}{path}"
        if query:
            encoded = urllib.parse.urlencode(
                {key: str(value) for key, value in query.items()}
            )
            url = f"{url}?{encoded}"
        response = self._transport.request_json(
            method,
            url,
            payload=payload,
            headers=self._headers,
            timeout_seconds=timeout_seconds or self._timeout_seconds,
        )
        if not isinstance(response, Mapping):
            raise MemOSResponseError(f"{method} {url} returned a non-object response")
        return response

    @staticmethod
    def _require_message(
        response: Mapping[str, object], expected: str, endpoint: str
    ) -> None:
        actual = response.get("message")
        if actual != expected:
            raise MemOSResponseError(
                f"{endpoint} returned message {actual!r}, expected {expected!r}"
            )

    @staticmethod
    def _parse_tasks(
        response: Mapping[str, object], user_id: str
    ) -> tuple[SchedulerTask, ...]:
        data = response.get("data")
        if not isinstance(data, list):
            raise MemOSResponseError(
                f"scheduler status for user {user_id!r} must contain a data list"
            )
        tasks: list[SchedulerTask] = []
        for item in data:
            if not isinstance(item, Mapping):
                raise MemOSResponseError(
                    f"scheduler status for user {user_id!r} contains a non-object task"
                )
            task_id = item.get("task_id")
            status = item.get("status")
            if not isinstance(task_id, str) or not task_id:
                raise MemOSResponseError(
                    f"scheduler status for user {user_id!r} has an invalid task_id"
                )
            if status not in VALID_STATUSES:
                raise MemOSResponseError(
                    f"scheduler task {task_id!r} has invalid status {status!r}"
                )
            tasks.append(SchedulerTask(task_id=task_id, status=str(status)))
        return tuple(tasks)

    @staticmethod
    def _validate_task_history(
        user_id: str, tasks: Sequence[SchedulerTask]
    ) -> None:
        failed = [task for task in tasks if task.status in {"failed", "cancelled"}]
        if failed:
            details = ", ".join(
                f"{task.task_id}:{task.status}" for task in failed[:10]
            )
            raise MemOSAPIError(
                f"scheduler has failed or cancelled tasks for user {user_id!r}: {details}"
            )

    @staticmethod
    def _raise_insufficient_history(
        user_id: str,
        tasks: Sequence[SchedulerTask],
        minimum_tasks: int,
        visibility_timeout_seconds: float,
    ) -> None:
        if not tasks:
            raise MemOSAPIError(
                f"scheduler status is empty for user {user_id!r} after "
                f"{visibility_timeout_seconds:g}s; expected at least "
                f"{minimum_tasks} task records"
            )
        completed = sum(task.status == "completed" for task in tasks)
        raise MemOSAPIError(
            f"scheduler reports {completed} completed tasks but expected "
            f"{minimum_tasks} for user {user_id!r}"
        )
