"""LoCoMo dataset adapter parsing ``locomo10.json`` into (seeds, queries)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from mem_eval.common.contracts.dataset_types import (
    Dataset,
    DatasetQueryCase,
    DatasetScope,
    MemorySeed,
)

_DEFAULT_DATA = "evaluation/benchmark/data/locomo10.json"
_DATE_FMT = "%I:%M %p on %d %B, %Y"
_ADVERSARIAL = 5


def _parse_dt(date_str: str) -> datetime | None:
    try:
        return datetime.strptime(date_str.strip(), _DATE_FMT)
    except (ValueError, AttributeError):
        return None


def _session_num(key: str) -> int:
    return int(key.split("_")[1])


def _message_content(msg: Mapping[str, Any]) -> str:
    text = f"[{msg.get('speaker', 'unknown')}]: {msg.get('text', '')}"
    caption = str(msg.get("blip_caption", "") or "")
    img = msg.get("img_url")
    if img and caption:
        text += f" [Image: {caption}]"
    return text


class LoCoMoDataset(Dataset):
    """LoCoMo JSON adapter yielding MemorySeed and DatasetQueryCase records."""

    name = "locomo"

    def __init__(
        self,
        path: str = _DEFAULT_DATA,
        samples: Sequence[int] | None = None,
        max_questions: int | None = None,
        scope_org: str = "locomo",
    ) -> None:
        self._path = path
        self._scope_org = scope_org
        self._seeds: list[MemorySeed] = []
        self._queries: list[DatasetQueryCase] = []
        if os.path.exists(path):
            self._parse(path, samples, max_questions)

    def _parse(
        self,
        path: str,
        samples: Sequence[int] | None,
        max_questions: int | None,
    ) -> None:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        indices = list(samples) if samples is not None else list(range(len(data)))
        for idx in indices:
            sample_id = f"sample_{idx}"
            scope = DatasetScope(org=self._scope_org, user=sample_id)
            self._parse_sample(data[idx], sample_id, scope)
        if max_questions is not None:
            self._queries = self._queries[:max_questions]

    def _parse_sample(self, sample: Mapping[str, Any], sample_id: str, scope: DatasetScope) -> None:
        conv = sample.get("conversation", {})
        session_keys = sorted(
            (k for k in conv if k.startswith("session_") and not k.endswith("_date_time")),
            key=_session_num,
        )
        for sk in session_keys:
            base_dt = _parse_dt(conv.get(f"{sk}_date_time", ""))
            for turn, msg in enumerate(conv[sk], start=1):
                key = f"{sample_id}/D{_session_num(sk)}:{turn}"
                self._seeds.append(
                    MemorySeed(
                        key=key,
                        content=_message_content(msg),
                        scope=scope,
                        tags=[sk],
                        metadata={"session": sk, "speaker": str(msg.get("speaker", ""))},
                        occurred_at=(base_dt + timedelta(seconds=turn) if base_dt else None),
                    )
                )
        for q_idx, qa in enumerate(sample.get("qa", [])):
            category = qa.get("category", "")
            if category == _ADVERSARIAL:
                continue
            relevant = {f"{sample_id}/{ev.strip()}" for ev in qa.get("evidence", []) if ev}
            self._queries.append(
                DatasetQueryCase(
                    query_id=f"{sample_id}_qa{q_idx}",
                    text=str(qa["question"]),
                    scope=scope,
                    relevant_keys=relevant,
                    expected_answer=str(qa.get("answer", "")),
                    top_k=20,
                    metadata={"category": str(category), "bucket": f"cat{category}"},
                )
            )

    def _require_loaded(self) -> None:
        if not self._seeds and not self._queries:
            raise FileNotFoundError(
                f"LoCoMo dataset missing at {self._path}. "
                "Download locomo10.json from https://github.com/snap-research/LoCoMo."
            )

    def seeds(self) -> Sequence[MemorySeed]:
        self._require_loaded()
        return self._seeds

    def queries(self) -> Sequence[DatasetQueryCase]:
        self._require_loaded()
        return self._queries


__all__ = ["LoCoMoDataset"]
