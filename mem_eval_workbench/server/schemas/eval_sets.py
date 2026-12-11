"""Pydantic v2 request models for targeted evaluation sets and sampling previews."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class EvalSetPreviewRequest(BaseModel):
    """Payload for previewing targeted query IDs against the dataset catalog."""

    model_config = ConfigDict(extra="allow")

    query_ids: Any = None


class EvalSetCreateRequest(BaseModel):
    """Payload for persisting a reusable targeted evaluation set."""

    model_config = ConfigDict(extra="allow")

    query_ids: Any = None
    label: str = ""
    source_run: str = ""
