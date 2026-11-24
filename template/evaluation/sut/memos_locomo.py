"""Adapter from the server LoCoMo runner's memory API to MemOS HTTP endpoints."""

from __future__ import annotations

import hashlib
import time

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from .memos_api import MemOSAPI, MemOSAPIError, MemOSResponseError


@dataclass(frozen=True)
class MemOSLoCoMoItem:
    unit_id: str
    content: str
    score: float
    level: Any


@dataclass(frozen=True)
class MemOSLoCoMoResult:
    items: tuple[MemOSLoCoMoItem, ...]
    trajectory: tuple[Any, ...]


class MemOSLoCoMoBridge:
    """Emulate the `add/search/inspect` surface used by test_locomo_v5."""

    def __init__(
        self,
        *,
        api: MemOSAPI,
        scope_tag: str,
        search_mode: str = "fast",
        scheduler_timeout_seconds: float = 6 * 60 * 60,
        task_visibility_timeout_seconds: float = 30.0,
        allow_preexisting: bool = False,
    ) -> None:
        if not scope_tag:
            raise ValueError("scope_tag must not be empty")
        if search_mode not in {"fast", "fine", "mixture"}:
            raise ValueError("search_mode must be fast, fine, or mixture")
        if scheduler_timeout_seconds <= 0:
            raise ValueError("scheduler_timeout_seconds must be positive")
        if task_visibility_timeout_seconds < 0:
            raise ValueError("task_visibility_timeout_seconds must be non-negative")
        if not isinstance(allow_preexisting, bool):
            raise TypeError("allow_preexisting must be a boolean")
        self._api = api
        self._scope_tag = scope_tag
        self._search_mode = search_mode
        self._scheduler_timeout_seconds = scheduler_timeout_seconds
        self._task_visibility_timeout_seconds = task_visibility_timeout_seconds
        self._allow_preexisting = allow_preexisting
        self._users: dict[str, dict[str, Any]] = {}

    def add(
        self,
        content: str,
        scope: Any,
        *,
        security: Any | None = None,
        tags: Sequence[str] | None = None,
        system_metadata: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
        **_: object,
    ) -> list[object]:
        del security
        user_id = self._user_id(scope)
        state = self._state(user_id)
        metadata = dict(system_metadata or {})
        session = str(metadata.get("session") or (tags[0] if tags else "session"))
        message: dict[str, object] = {
            "role": _role_from_content(content),
            "content": content,
        }
        if occurred_at is not None:
            message["chat_time"] = occurred_at.isoformat()
        try:
            started = time.monotonic()
            added = self._api.add(
                [message],
                user_id,
                f"locomo_{session}",
                batch_size=1,
                info=metadata,
                tags=tags,
            )
        except Exception as error:
            state["errors"].append(f"add failed: {type(error).__name__}: {error}")
            raise
        finally:
            elapsed = time.monotonic() - started
            state["add_elapsed_seconds"] += elapsed
            state["add_latencies_seconds"].append(elapsed)
        state["add_calls"] += 1
        state["added_records"] += len(added)
        return added

    def search(
        self,
        question: str,
        context: Any,
        *,
        security: Any | None = None,
        top_k: int = 10,
        **_: object,
    ) -> MemOSLoCoMoResult:
        del security
        if top_k <= 0:
            raise ValueError("top_k must be positive")
        scope = getattr(context, "scope", None)
        if scope is None:
            raise ValueError("LoCoMo search context has no scope")
        user_id = self._user_id(scope)
        state = self._state(user_id)
        if state["errors"]:
            raise MemOSAPIError(
                f"MemOS add failed for user {user_id!r}: {state['errors'][0]}"
            )
        if state["add_calls"] == 0 and not self._allow_preexisting:
            raise MemOSAPIError(
                f"MemOS has no submitted add calls for user {user_id!r}; "
                "refusing to search an uninitialized memory stream"
            )

        if state["synced_add_calls"] < state["add_calls"]:
            started = time.monotonic()
            wait = self._api.wait_for_scheduler(
                user_id,
                timeout_seconds=self._scheduler_timeout_seconds,
                minimum_tasks=state["add_calls"],
                task_visibility_timeout_seconds=(
                    self._task_visibility_timeout_seconds
                ),
            )
            elapsed = time.monotonic() - started
            state["scheduler_wait_seconds"] += elapsed
            state["scheduler_wait_latencies_seconds"].append(elapsed)
            state["wait_calls"] += 1
            state["scheduler_tasks"] = len(wait.tasks)
            state["synced_add_calls"] = state["add_calls"]

        started = time.monotonic()
        try:
            payload = self._api.search(
                query=question,
                user_id=user_id,
                top_k=top_k,
                mode=self._search_mode,
            )
        finally:
            elapsed = time.monotonic() - started
            state["search_elapsed_seconds"] += elapsed
            state["search_latencies_seconds"].append(elapsed)
        records = _flatten_search_records(payload)
        state["search_result_counts"].append(len(records))
        items: list[MemOSLoCoMoItem] = []
        for index, record in enumerate(records):
            content = str(record.get("memory") or "").strip()
            if not content:
                continue
            unit_id = str(
                record.get("id")
                or record.get("unit_id")
                or _content_id(content, index)
            )
            state["records"][unit_id] = {
                "content": content,
                "created_at": _record_timestamp(record),
            }
            items.append(
                MemOSLoCoMoItem(
                    unit_id=unit_id,
                    content=content,
                    score=_record_score(record),
                    level=SimpleNamespace(value="L2"),
                )
            )
        state["search_calls"] += 1
        state["last_result_count"] = len(items)
        trajectory = (
            SimpleNamespace(
                stage="memos_api",
                channel=None,
                candidate_count=len(items),
                cost_ms=round(elapsed * 1000.0, 3),
                detail={"mode": self._search_mode, "top_k": top_k},
            ),
        )
        return MemOSLoCoMoResult(items=tuple(items), trajectory=trajectory)

    def inspect(
        self,
        unit_ids: Sequence[str],
        scope: Any,
        *,
        security: Any | None = None,
        **_: object,
    ) -> list[Any]:
        del security
        state = self._state(self._user_id(scope))
        state["inspect_calls"] += 1
        records = state["records"]
        units = []
        for unit_id in unit_ids:
            record = records.get(str(unit_id))
            if record is None:
                continue
            units.append(
                SimpleNamespace(
                    id=str(unit_id),
                    content=record["content"],
                    temporal=SimpleNamespace(t_message=record["created_at"]),
                )
            )
        return units

    def snapshot(self) -> dict[str, Any]:
        users: dict[str, dict[str, Any]] = {}
        all_add_latencies: list[float] = []
        all_wait_latencies: list[float] = []
        all_search_latencies: list[float] = []
        all_result_counts: list[float] = []
        for user_id, state in sorted(self._users.items()):
            add_latencies = list(state["add_latencies_seconds"])
            wait_latencies = list(state["scheduler_wait_latencies_seconds"])
            search_latencies = list(state["search_latencies_seconds"])
            result_counts = list(state["search_result_counts"])
            all_add_latencies.extend(add_latencies)
            all_wait_latencies.extend(wait_latencies)
            all_search_latencies.extend(search_latencies)
            all_result_counts.extend(result_counts)
            users[user_id] = {
                "add_calls": state["add_calls"],
                "added_records": state["added_records"],
                "synced_add_calls": state["synced_add_calls"],
                "wait_calls": state["wait_calls"],
                "scheduler_tasks": state["scheduler_tasks"],
                "search_calls": state["search_calls"],
                "inspect_calls": state["inspect_calls"],
                "last_result_count": state["last_result_count"],
                "add_elapsed_seconds": round(
                    state["add_elapsed_seconds"], 6
                ),
                "scheduler_wait_seconds": round(
                    state["scheduler_wait_seconds"], 6
                ),
                "memory_build_elapsed_seconds": round(
                    state["add_elapsed_seconds"]
                    + state["scheduler_wait_seconds"],
                    6,
                ),
                "search_elapsed_seconds": round(
                    state["search_elapsed_seconds"], 6
                ),
                "add_enqueue_latency": _latency_stats(add_latencies),
                "scheduler_wait_latency": _latency_stats(wait_latencies),
                "search_latency": _latency_stats(search_latencies),
                "search_result_count": _value_stats(result_counts),
                "errors": list(state["errors"]),
            }
        return {
            "scope_tag": self._scope_tag,
            "search_mode": self._search_mode,
            "allow_preexisting": self._allow_preexisting,
            "users": users,
            "latency_summary": {
                "add_enqueue": _latency_stats(all_add_latencies),
                "scheduler_wait": _latency_stats(all_wait_latencies),
                "search": _latency_stats(all_search_latencies),
            },
            "search_result_count": _value_stats(all_result_counts),
        }

    def _user_id(self, scope: Any) -> str:
        user = str(getattr(scope, "user", "")).strip()
        if not user:
            raise ValueError("LoCoMo scope has no user")
        conversation = user.removeprefix("conv_")
        if not conversation:
            raise ValueError("LoCoMo scope user must identify a conversation")
        return f"locomo_exp_user_{conversation}_{self._scope_tag}"

    def _state(self, user_id: str) -> dict[str, Any]:
        return self._users.setdefault(
            user_id,
            {
                "add_calls": 0,
                "added_records": 0,
                "synced_add_calls": 0,
                "wait_calls": 0,
                "scheduler_tasks": 0,
                "search_calls": 0,
                "inspect_calls": 0,
                "last_result_count": 0,
                "add_elapsed_seconds": 0.0,
                "add_latencies_seconds": [],
                "scheduler_wait_seconds": 0.0,
                "scheduler_wait_latencies_seconds": [],
                "search_elapsed_seconds": 0.0,
                "search_latencies_seconds": [],
                "search_result_counts": [],
                "errors": [],
                "records": {},
            },
        )


def _latency_stats(samples: Sequence[float]) -> dict[str, float | int]:
    values = sorted(float(value) for value in samples)
    if not values:
        return {
            "sample_count": 0,
            "sum_seconds": 0.0,
            "p50_seconds": 0.0,
            "p95_seconds": 0.0,
            "max_seconds": 0.0,
        }
    return {
        "sample_count": len(values),
        "sum_seconds": round(sum(values), 6),
        "p50_seconds": round(_percentile(values, 0.50), 6),
        "p95_seconds": round(_percentile(values, 0.95), 6),
        "max_seconds": round(values[-1], 6),
    }


def _value_stats(samples: Sequence[float]) -> dict[str, float | int]:
    values = sorted(float(value) for value in samples)
    if not values:
        return {
            "sample_count": 0,
            "min": 0,
            "p50": 0,
            "p95": 0,
            "max": 0,
        }
    return {
        "sample_count": len(values),
        "min": int(values[0]),
        "p50": round(_percentile(values, 0.50), 3),
        "p95": round(_percentile(values, 0.95), 3),
        "max": int(values[-1]),
    }


def _percentile(values: Sequence[float], quantile: float) -> float:
    if len(values) == 1:
        return float(values[0])
    position = (len(values) - 1) * quantile
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    fraction = position - lower
    return float(values[lower]) + (
        float(values[upper]) - float(values[lower])
    ) * fraction


def _role_from_content(content: str) -> str:
    stripped = content.lstrip().lower()
    if stripped.startswith("[assistant]") or stripped.startswith("assistant:"):
        return "assistant"
    return "user"


def _flatten_search_records(payload: Mapping[str, object]) -> list[Mapping[str, Any]]:
    text_mem = payload.get("text_mem")
    if text_mem is None:
        return []
    if not isinstance(text_mem, list):
        raise MemOSResponseError("MemOS search data.text_mem must be a list")
    records: list[Mapping[str, Any]] = []
    for bucket in text_mem:
        if not isinstance(bucket, Mapping):
            raise MemOSResponseError("MemOS search text_mem bucket must be an object")
        memories = bucket.get("memories", [])
        if not isinstance(memories, list):
            raise MemOSResponseError("MemOS search text_mem bucket has no memories list")
        for memory in memories:
            if not isinstance(memory, Mapping):
                raise MemOSResponseError("MemOS search memory must be an object")
            records.append(memory)
    preference = payload.get("pref_string")
    if isinstance(preference, str) and preference.strip():
        records.append({"id": "memos-preferences", "memory": preference.strip()})
    return records


def _record_timestamp(record: Mapping[str, Any]) -> datetime | None:
    metadata = record.get("metadata")
    if isinstance(metadata, Mapping):
        sources = metadata.get("sources")
        if isinstance(sources, list):
            for source in sources:
                if not isinstance(source, Mapping):
                    continue
                parsed = _parse_datetime(source.get("chat_time"))
                if parsed is not None:
                    return parsed
        for key in ("created_at", "chat_time"):
            parsed = _parse_datetime(metadata.get(key))
            if parsed is not None:
                return parsed
    for key in ("created_at", "chat_time"):
        parsed = _parse_datetime(record.get(key))
        if parsed is not None:
            return parsed
    return None


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _record_score(record: Mapping[str, Any]) -> float:
    metadata = record.get("metadata")
    if isinstance(metadata, Mapping):
        value = metadata.get("relativity", metadata.get("score", 0.0))
    else:
        value = record.get("score", 0.0)
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _content_id(content: str, index: int) -> str:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:20]
    return f"memos-{digest}-{index}"
