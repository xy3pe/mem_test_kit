"""Canonical benchmark dataset sources."""

from __future__ import annotations

from mem_eval.benchmark.sources.beam import BEAM_CONTEXT_PROFILES, BEAMSource
from mem_eval.benchmark.sources.daily_v1_catalog import (
    CATALOG_EXTENDED_SOURCES,
    MAPPING_VERSION,
    DailyV1CatalogSource,
)
from mem_eval.benchmark.sources.jsonl_dataset import JsonlDataset
from mem_eval.benchmark.sources.locomo_refined import LOCOMO_CONTEXT_PROFILES, LoCoMoRefinedSource
from mem_eval.benchmark.sources.longmemeval import LONGMEMEVAL_CONTEXT_PROFILES, LongMemEvalSource
from mem_eval.benchmark.sources.personamem import PERSONAMEM_CONTEXT_PROFILES, PersonaMemSource

__all__ = [
    "BEAM_CONTEXT_PROFILES",
    "CATALOG_EXTENDED_SOURCES",
    "LOCOMO_CONTEXT_PROFILES",
    "LONGMEMEVAL_CONTEXT_PROFILES",
    "MAPPING_VERSION",
    "PERSONAMEM_CONTEXT_PROFILES",
    "BEAMSource",
    "DailyV1CatalogSource",
    "JsonlDataset",
    "LoCoMoRefinedSource",
    "LongMemEvalSource",
    "PersonaMemSource",
]
