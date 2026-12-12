"""Presentation order shared by the workbench, HTML dashboard and Markdown reports."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

CONFIG_LABELS = {
    "baseline_top50": "基线 Top 50",
    "infer_false_keyword_top50": "关闭推理 · 关键词 Top 50",
    "resurface_default_top50": "Top 50",
    "mnemotree_default_top50": "Top 50",
}
_RANK = {group: index for index, group in enumerate(CONFIG_LABELS)}


def config_sort_key(row: Mapping[str, Any]) -> tuple[int, str, str]:
    """Keep routine configurations first even when a rerun finishes out of order."""
    group = str(row.get("config_group") or "")
    subject = str(row.get("subject_name") or row.get("subject_id") or "")
    return _RANK.get(group, len(_RANK)), subject, group


def display_rows(
    rows: Iterable[Mapping[str, Any]], *, archived: bool = False
) -> list[Mapping[str, Any]]:
    """Newest periods first, retaining configuration order within each period or batch."""

    def period(row: Mapping[str, Any]) -> str:
        key = (row.get("date_dir") or row.get("batch_id")) if archived else row.get("week")
        return str(key or row.get("run_date") or "")

    return sorted(sorted(rows, key=config_sort_key), key=period, reverse=True)
