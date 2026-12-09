"""Translate the console selection into the daily runner's sampling contract."""

from functools import lru_cache
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

import yaml

from ..benchmark.source import parse_sampling_config
from ..contracts.specs import canonical_sha256


KIT = Path(__file__).resolve().parents[3]
_QID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,160}$")
_EVAL_SET_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
MAX_TARGETED_QUERIES = 500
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


def validate_query_ids(raw_ids):
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("定向题单至少需要提供 1 个题目 ID（query_ids）")
    cleaned = []
    seen = set()
    for item in raw_ids:
        if not isinstance(item, str) or not _QID_RE.fullmatch(item.strip()):
            raise ValueError(f"无效的题目 ID: {item!r}")
        qid = item.strip()
        if qid not in seen:
            seen.add(qid)
            cleaned.append(qid)
    if len(cleaned) > MAX_TARGETED_QUERIES:
        raise ValueError(f"单次定向题单最多支持 {MAX_TARGETED_QUERIES} 道题")
    return cleaned


def validate_sample(sample):
    if type(sample) is str and sample in PRESETS:
        return sample
    if isinstance(sample, dict) and sample.get("kind") == "targeted":
        qids = validate_query_ids(sample.get("query_ids"))
        label = str(sample.get("label") or "").strip()[:120]
        source_run = str(sample.get("source_run") or "").strip()[:160]
        out = {"kind": "targeted", "query_ids": qids}
        if label:
            out["label"] = label
        if source_run:
            out["source_run"] = source_run
        return out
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
    if isinstance(sample, str):
        return catalog()[sample]["count"]
    if isinstance(sample, dict) and sample.get("kind") == "targeted":
        return len(sample["query_ids"])
    return count_quotas(sample["quotas"])


def sampling_contract(kit, sample):
    """Return the original preset path or a task-specific document to freeze."""
    sample = validate_sample(sample)
    if isinstance(sample, dict) and sample.get("kind") == "targeted":
        qids = sample["query_ids"]
        full = yaml.safe_load((kit / PRESETS["full"][1]).read_text(encoding="utf-8"))["sampling"]
        index = _targeted_question_index(kit, None)
        if index is not None and all(
            qid in index and index[qid]["source_id"] in full["sources"] for qid in qids
        ):
            needed_sources = {index[qid]["source_id"] for qid in qids}
            sources = {
                src: entry
                for src, entry in full["sources"].items()
                if src in needed_sources
            }
        else:
            sources = full["sources"]
        digest = canonical_sha256({"targeted_query_ids": qids})
        return None, {
            "sampling": {
                "selection_key": "targeted-" + digest[:16],
                "selection_kind": "targeted",
                "is_smoke": True,
                "targeted_query_ids": qids,
                "sources": sources,
            }
        }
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


def _targeted_question_index(kit: Path, bench: Path | None) -> dict | None:
    for root in (bench, kit):
        if root and (path := root / "datasets/daily-v1/daily-v1-query-details.jsonl").is_file():
            break
    else:
        return None
    questions = {}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            query = row.get("query", row)
            if not isinstance(query, dict):
                continue
            qid = query.get("query_id")
            if not qid or qid in questions:
                continue
            source = row.get("source_id") or str(row.get("query_key") or "").partition(":")[0]
            questions[qid] = {
                "query_id": qid, "source_id": source or "unknown", "history_id": query.get("history_id") or qid,
                "question": query.get("question") or "", "canonical_family": query.get("canonical_family") or "",
            }
    return questions


def targeted_question_catalog(kit: Path, *, bench: Path | None = None) -> dict:
    index = _targeted_question_index(kit, bench)
    fields = ("query_id", "source_id", "canonical_family", "question")
    return {
        "catalog_available": index is not None,
        "questions": [{key: row[key] for key in fields} for row in (index or {}).values()],
    }


def preview_targeted_queries(kit: Path, query_ids: list[str], *, bench: Path | None = None) -> dict:
    """Resolve targeted query_ids against the daily-v1 catalog to report unique history count."""
    qids = validate_query_ids(query_ids)
    index = _targeted_question_index(kit, bench)
    if index is None:
        return {
            "catalog_available": False,
            "query_count": len(qids),
            "history_count": len(qids),
            "by_dataset": {},
            "matched_ids": qids,
            "missing_ids": [],
        }
    matched_ids = [qid for qid in qids if qid in index]
    missing_ids = [qid for qid in qids if qid not in index]
    by_dataset: dict[str, int] = {}
    histories: set[tuple[str, str]] = set()
    for qid in matched_ids:
        row = index[qid]
        src = row["source_id"]
        by_dataset[src] = by_dataset.get(src, 0) + 1
        histories.add((src, row["history_id"]))
    return {
        "catalog_available": True,
        "query_count": len(matched_ids),
        "history_count": len(histories),
        "by_dataset": by_dataset,
        "matched_ids": matched_ids,
        "missing_ids": missing_ids,
    }


def save_eval_set(root: Path, query_ids: list[str], *, label: str = "", source_run: str = "") -> dict:
    qids = validate_query_ids(query_ids)
    es_id = uuid4().hex[:24]
    es_dir = Path(root) / "eval-sets"
    es_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "id": es_id,
        "kind": "targeted",
        "label": str(label or f"定向复测 ({len(qids)} 题)").strip()[:120],
        "source_run": str(source_run or "").strip()[:160],
        "query_ids": qids,
        "query_count": len(qids),
    }
    target = es_dir / f"{es_id}.json"
    with NamedTemporaryFile("w", dir=es_dir, delete=False, encoding="utf-8") as handle:
        json.dump(doc, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
        tmp = handle.name
    os.replace(tmp, target)
    return doc


def get_eval_set(root: Path, eval_set_id: str) -> dict:
    eid = str(eval_set_id or "").strip()
    if not _EVAL_SET_ID_RE.fullmatch(eid):
        raise ValueError("无效的定向题单 ID")
    target = Path(root) / "eval-sets" / f"{eid}.json"
    if not target.is_file():
        raise FileNotFoundError("定向题单不存在")
    return json.loads(target.read_text(encoding="utf-8"))
