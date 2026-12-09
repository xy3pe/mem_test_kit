"""数据集适配器：把各家原生格式归一到 ``MemorySeed`` / ``QueryCase``。"""

from __future__ import annotations

from .jsonl_dataset import JsonlDataset
from .beam_source import BEAMSource
from .locomo_adapter import LoCoMoDataset
from .locomo_refined_source import LoCoMoRefinedSource
from .longmemeval_adapter import LongMemEvalDataset
from .longmemeval_source import LongMemEvalSource
from .personamem_source import PersonaMemSource
from .selection import (
    SelectionCapacityError,
    SelectionError,
    select_query_first,
    selection_fingerprint,
)
from .source import (
    Capability,
    DatasetSource,
    SOURCE_REGISTRY,
    SourceRegistry,
    SourceRegistryError,
    SourceSelectionRequest,
    extract_targeted_query_ids,
    materialize_sampling_config,
    parse_sampling_config,
)
from .task_family import (
    DEFAULT_TASK_FAMILY_MAP,
    FamilyMapping,
    MappingRule,
    TaskFamilyMap,
    TaskFamilyMappingError,
)

__all__ = [
    "BEAMSource",
    "Capability",
    "DEFAULT_TASK_FAMILY_MAP",
    "DatasetSource",
    "FamilyMapping",
    "JsonlDataset",
    "LoCoMoDataset",
    "LoCoMoRefinedSource",
    "LongMemEvalDataset",
    "LongMemEvalSource",
    "MappingRule",
    "PersonaMemSource",
    "extract_targeted_query_ids",
    "materialize_sampling_config",
    "parse_sampling_config",
    "SOURCE_REGISTRY",
    "SelectionCapacityError",
    "SelectionError",
    "SourceRegistry",
    "SourceRegistryError",
    "SourceSelectionRequest",
    "TaskFamilyMap",
    "TaskFamilyMappingError",
    "select_query_first",
    "selection_fingerprint",
]
