"""Pydantic v2 request models for operational maintenance, alerts, and cache settings."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class MaintenancePruneRequest(BaseModel):
    """Payload for dry-run or applied retention cleanup."""

    model_config = ConfigDict(extra="allow")

    keep_days: Any = 7
    apply: Any = False
    skip_backend: Any = False


class AlertPolicyRequest(BaseModel):
    """Payload for saving regression gate webhook alert settings."""

    model_config = ConfigDict(extra="allow")

    enabled: Any = False
    webhook_url: Any = ""
    max_score_drop_pct: Any = 3.0
    max_retrieval_p95_increase_pct: Any = 25.0
    notify_on_judge_change: Any = True


class CacheDefaultsUpdateRequest(BaseModel):
    """Payload for updating default LLM / embedding cache switches."""

    model_config = ConfigDict(extra="allow")

    llm: Any = None
    embedding: Any = None
