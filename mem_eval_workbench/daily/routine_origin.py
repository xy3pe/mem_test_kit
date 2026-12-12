"""Routine plan identity and batch origin resolution shared by runner, server, and webhooks.

A routine batch records ``routine_plan`` (which plan it ran) and ``trigger`` (scheduled or
manual) in ``.console-suite/suite.json``. Batches written before routine plans existed only
carry ``trigger_source``; :func:`batch_origin` maps those legacy values read-only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

PLAN_DAILY = "daily"
PLAN_WEEKLY = "weekly_locomo"
PLAN_IDS: tuple[str, ...] = (PLAN_DAILY, PLAN_WEEKLY)

TRIGGER_SCHEDULE = "schedule"
TRIGGER_MANUAL = "manual"
TRIGGERS: tuple[str, ...] = (TRIGGER_SCHEDULE, TRIGGER_MANUAL)

SOURCE_PROFILE_SUITE = "profile_suite"
SOURCE_ROUTINE = "routine"
SOURCE_MANUAL = "manual"

_LEGACY_SOURCES: dict[str, tuple[str, str]] = {
    "daily": (PLAN_DAILY, TRIGGER_SCHEDULE),
    "daily_schedule": (PLAN_DAILY, TRIGGER_SCHEDULE),
    "daily_scheduled": (PLAN_DAILY, TRIGGER_SCHEDULE),
    "weekly_schedule": (PLAN_WEEKLY, TRIGGER_SCHEDULE),
    "daily_manual": ("", TRIGGER_MANUAL),
    SOURCE_PROFILE_SUITE: ("", TRIGGER_MANUAL),
}


def _trigger_source(meta: Mapping[str, Any]) -> str:
    return str(meta.get("trigger_source") or "").strip()


def batch_origin(meta: Mapping[str, Any] | None) -> tuple[str, str]:
    """Return ``(routine_plan, trigger)`` for a suite/state document, mapping legacy values."""
    doc = meta if isinstance(meta, Mapping) else {}
    plan = str(doc.get("routine_plan") or "").strip()
    trigger = str(doc.get("trigger") or "").strip()
    if plan or trigger:
        return (plan if plan in PLAN_IDS else ""), (
            trigger if trigger in TRIGGERS else TRIGGER_MANUAL
        )
    source = _trigger_source(doc)
    return _LEGACY_SOURCES.get(source, ("", TRIGGER_MANUAL))


def batch_kind(meta: Mapping[str, Any] | None, *, is_formal_daily: bool) -> str:
    """Classify a batch as ``daily_routine``/``weekly_routine``/``comparison``/``custom_suite``."""
    doc = meta if isinstance(meta, Mapping) else {}
    if _trigger_source(doc) == SOURCE_PROFILE_SUITE:
        return "comparison"
    plan, _ = batch_origin(doc)
    if plan == PLAN_WEEKLY:
        return "weekly_routine"
    implicit_daily = is_formal_daily and not _trigger_source(doc) and not doc.get("trigger")
    if plan == PLAN_DAILY or implicit_daily:
        return "daily_routine"
    return "custom_suite"


def is_scheduled_routine(meta: Mapping[str, Any] | None) -> bool:
    """Return True when the batch was started by a routine plan's schedule."""
    if not meta or (not meta.get("trigger") and _trigger_source(meta) == "daily"):
        return False
    plan, trigger = batch_origin(meta)
    return bool(plan) and trigger == TRIGGER_SCHEDULE


__all__ = [
    "PLAN_DAILY",
    "PLAN_IDS",
    "PLAN_WEEKLY",
    "SOURCE_MANUAL",
    "SOURCE_PROFILE_SUITE",
    "SOURCE_ROUTINE",
    "TRIGGERS",
    "TRIGGER_MANUAL",
    "TRIGGER_SCHEDULE",
    "batch_kind",
    "batch_origin",
    "is_scheduled_routine",
]
