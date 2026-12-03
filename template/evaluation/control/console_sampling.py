"""Translate the console selection into the daily runner's sampling contract."""

from functools import lru_cache
from pathlib import Path

import yaml

from ..benchmark.source import parse_sampling_config
from ..contracts.specs import canonical_sha256


KIT = Path(__file__).resolve().parents[3]
PRESETS = {
    "one": ("中文单题 · TimlMemBench", "template/evaluation/configs/multi_dataset_sampling.console-one.yml"),
    "mini": ("四数据集 · Mini 8", "local-mini8/sampling.yml"),
    "daily": ("每日标准集", "template/evaluation/configs/multi_dataset_sampling.daily.yml"),
    "extended": ("每日扩展集", "template/evaluation/configs/multi_dataset_sampling.daily-422.yml"),
    "full": ("完整题库", "template/evaluation/configs/multi_dataset_sampling.daily-444.yml"),
}


def count_quotas(quotas):
    return sum(sum(row.values()) for row in quotas.values())


@lru_cache(maxsize=4)
def catalog(kit=KIT):
    presets = {}
    for name, (label, filename) in PRESETS.items():
        doc = yaml.safe_load((kit / filename).read_text(encoding="utf-8"))
        quotas = {src: req.family_query_quotas for src, req in parse_sampling_config(doc).items()}
        presets[name] = {"label": label, "quotas": quotas, "count": count_quotas(quotas)}
    return presets


def validate_sample(sample):
    if type(sample) is str and sample in PRESETS:
        return sample
    if not isinstance(sample, dict) or set(sample) != {"view", "quotas"} or sample["view"] not in ("dataset", "dimension"):
        raise ValueError("请选择有效的数据集或测试维度")
    quotas = sample["quotas"]
    if not isinstance(quotas, dict) or not quotas:
        raise ValueError("请至少选择一组评测样本")
    capacity = catalog()["full"]["quotas"]
    for src, row in quotas.items():
        if src not in capacity or not isinstance(row, dict) or not row:
            raise ValueError("样本来源无效或未选择题目")
        for family, n in row.items():
            if type(n) is not int or not 1 <= n <= capacity[src].get(family, 0):
                raise ValueError(f"无效的测试维度或题数 {src}/{family}")
    return {"view": sample["view"], "quotas": quotas}


def sample_count(sample):
    return catalog()[sample]["count"] if isinstance(sample, str) else count_quotas(sample["quotas"])


def sampling_contract(kit, sample):
    """Return the original preset path or a task-specific document to freeze."""
    sample = validate_sample(sample)
    if isinstance(sample, dict):
        quotas = sample["quotas"]
        preset = next((key for key, value in catalog(kit).items() if quotas == value["quotas"]), None)
        if preset is None:
            full = yaml.safe_load((kit / PRESETS["full"][1]).read_text(encoding="utf-8"))["sampling"]
            sources = {}
            for src, entry in full["sources"].items():
                if src in quotas:
                    ordered = {key: quotas[src][key] for key in entry["family_query_quotas"] if key in quotas[src]}
                    pool = {"selection_key": f'{full["selection_key"]}:{src}',
                            "family_query_quotas": entry["family_query_quotas"]}
                    sources[src] = {**entry, "family_query_quotas": ordered,
                                    "options": {**entry["options"], "selection_pool": pool}}
            digest = canonical_sha256(sources)
            return None, {"sampling": {"selection_key": "console-subset-" + digest[:20], "sources": sources}}
        sample = preset
    return kit / PRESETS[sample][1], None
