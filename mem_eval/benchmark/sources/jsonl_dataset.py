"""Generic JSONL evaluation dataset loader (seeds + queries)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any

from mem_eval.common.contracts.dataset_types import (
    Dataset,
    DatasetQueryCase,
    DatasetScope,
    MemorySeed,
)

_DEFAULT_SCOPE = DatasetScope(org="eval", user="u1")


def _to_scope(raw: Mapping[str, Any] | None, fallback: DatasetScope) -> DatasetScope:
    if not raw:
        return fallback
    return DatasetScope(
        org=str(raw.get("org", fallback.org)),
        user=str(raw.get("user", fallback.user)),
        agent=str(raw.get("agent", fallback.agent)),
        session=str(raw.get("session", fallback.session)),
        space=str(raw.get("space", fallback.space)),
    )


class JsonlDataset(Dataset):
    """Load MemorySeed and DatasetQueryCase records from a ``.jsonl`` file."""

    def __init__(
        self,
        path: str,
        name: str | None = None,
        default_scope: DatasetScope = _DEFAULT_SCOPE,
    ) -> None:
        self.name = name or os.path.splitext(os.path.basename(path))[0]
        self._seeds: list[MemorySeed] = []
        self._queries: list[DatasetQueryCase] = []
        self._load(path, default_scope)

    def _load(self, path: str, default_scope: DatasetScope) -> None:
        with open(path, encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                record = json.loads(line)
                kind = record.get("type")
                scope = _to_scope(record.get("scope"), default_scope)
                if kind == "seed":
                    self._seeds.append(
                        MemorySeed(
                            key=record["key"],
                            content=record["content"],
                            scope=scope,
                            tags=list(record.get("tags", [])),
                            metadata=dict(record.get("metadata", {})),
                        )
                    )
                elif kind == "query":
                    self._queries.append(
                        DatasetQueryCase(
                            query_id=record["query_id"],
                            text=record["text"],
                            scope=scope,
                            relevant_keys=set(record.get("relevant_keys", [])),
                            expected_answer=record.get("expected_answer", ""),
                            top_k=int(record.get("top_k", 10)),
                        )
                    )
                else:
                    raise ValueError(f"unknown record type: {kind!r} in {path}")

    def seeds(self) -> Sequence[MemorySeed]:
        return self._seeds

    def queries(self) -> Sequence[DatasetQueryCase]:
        return self._queries


__all__ = ["JsonlDataset"]
