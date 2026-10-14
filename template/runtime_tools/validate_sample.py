#!/usr/bin/env python3
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path


def parse_time(value: str):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def temporal_record_is_valid(record: dict) -> bool:
    count = record.get("context_count")
    dates = record.get("context_dates")
    message_dates = record.get("context_message_dates")
    event_dates = record.get("context_event_dates")
    retrieval_ranks = record.get("context_retrieval_ranks")
    if not isinstance(count, int) or count <= 0:
        return False
    arrays = (dates, message_dates, event_dates, retrieval_ranks)
    if any(not isinstance(values, list) or len(values) != count for values in arrays):
        return False
    if record.get("context_order") != "rrf_retrieval_order_after_cutoff":
        return False
    if sorted(retrieval_ranks) != list(range(1, count + 1)):
        return False
    # LongMemEval dialogue turns always provide observation time, which PR197
    # must preserve as t_message. The effective legacy date must match it.
    if any(not value for value in message_dates) or dates != message_dates:
        return False
    try:
        [parse_time(value) for value in message_dates]
    except (TypeError, ValueError):
        return False
    # RRF order is authoritative after cutoff; ranks must therefore remain the
    # identity permutation even though message times are not monotonic.
    return retrieval_ranks == list(range(1, count + 1))


if len(sys.argv) != 3:
    raise SystemExit(f"usage: {sys.argv[0]} RESULT_JSON ATTEMPT_DIR")

p = json.load(open(sys.argv[1], encoding="utf-8"))
attempt_dir = Path(sys.argv[2])
protocol = p.get("evaluation_protocol", {})
records = p.get("qa_records", [])
r = records[0] if len(records) == 1 else {}
cutoffs = r.get("cutoffs", {})
cases = p.get("cases", [])
retrieval_e2e_ms = (
    cases[0].get("memory_retrieval_e2e_wall_ms") if len(cases) == 1 else None
)
storage_recall_ms = cases[0].get("storage_recall_wall_ms") if len(cases) == 1 else None
retrieval_e2e_metric = p.get("metrics", {}).get(
    "memory_retrieval_e2e_wall_ms.avg", {}
)
storage_recall_metric = p.get("metrics", {}).get("storage_recall_wall_ms.avg", {})
attempt_manifest_path = attempt_dir / "attempt_manifest.json"
attempt_manifest = (
    json.loads(attempt_manifest_path.read_text(encoding="utf-8"))
    if attempt_manifest_path.is_file()
    else {}
)
api_path = attempt_dir / "api_audit.jsonl"
api_rows = (
    [
        json.loads(line)
        for line in api_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if api_path.is_file()
    else []
)
api_categories = [str(row.get("category", "")) for row in api_rows]
artifact_dir = attempt_dir / "artifacts"
pre_dedup = json.loads((artifact_dir / "pre_dedup_candidates.json").read_text())
persisted = json.loads((artifact_dir / "persisted_memory_units.json").read_text())
retrieval = json.loads((artifact_dir / "retrieval_audit.json").read_text())
artifact_manifest = json.loads((artifact_dir / "artifact_manifest.json").read_text())


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


manifest_hashes_valid = all(
    (attempt_dir / relative).is_file()
    and sha256_file(attempt_dir / relative) == info.get("sha256")
    for relative, info in attempt_manifest.get("files", {}).items()
)
answer_max_tokens = protocol.get("answer_max_tokens")
judge_max_tokens = protocol.get("judge_max_tokens")
ok = (
    p.get("dataset") == "longmemeval"
    and p.get("n_queries") == 1
    and len(p.get("cases", [])) == 1
    and isinstance(retrieval_e2e_ms, (int, float))
    and retrieval_e2e_ms > 0
    and isinstance(storage_recall_ms, (int, float))
    and storage_recall_ms > 0
    and retrieval_e2e_ms >= storage_recall_ms
    and isinstance(retrieval_e2e_metric.get("value"), (int, float))
    and retrieval_e2e_metric.get("value") > 0
    and isinstance(storage_recall_metric.get("value"), (int, float))
    and storage_recall_metric.get("value") > 0
    and len(records) == 1
    and bool(str(r.get("model_answer", "")).strip())
    and isinstance(r.get("judge_parsed"), bool)
    and set(cutoffs) == {"10", "20", "50"}
    and all(bool(str(v.get("model_answer", "")).strip()) for v in cutoffs.values())
    and all(isinstance(v.get("judge_parsed"), bool) for v in cutoffs.values())
    and all(temporal_record_is_valid(v) for v in cutoffs.values())
    and all(
        isinstance(v.get("context_contents"), list)
        and len(v["context_contents"]) == v.get("context_count")
        and sum(len(item) for item in v["context_contents"]) == v.get("context_chars")
        for v in cutoffs.values()
    )
    and temporal_record_is_valid(r)
    and protocol.get("version") == "0804"
    and protocol.get("context_mode") == "full_haystack"
    and protocol.get("granularity") == "dialogue_turn"
    and protocol.get("dialogue_turn_max_chars") == 4096
    and protocol.get("oversized_dialogue_turn")
    == "sentence_fallback_with_bounded_prior_context"
    and protocol.get("extraction_fidelity_mode") is False
    and protocol.get("retain_source") is False
    and protocol.get("chunk_size") == 1024
    and protocol.get("recall_top_k") == 200
    and protocol.get("answer_cutoffs") == [50, 10, 20]
    and protocol.get("infer") is True
    and protocol.get("raw_fallback") is False
    and protocol.get("raw_always") is False
    and protocol.get("answer_prompt_profile") == "mem0_longmemeval"
    and protocol.get("answer_prompt_sha256")
    == "59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf"
    and protocol.get("answer_temperature") == 0.0
    and protocol.get("judge_max_tokens") == 4096
    and protocol.get("judge_prompt_profile") == "mem0_longmemeval"
    and protocol.get("artifact_schema") == "longmemeval_lossless_evidence_v1"
    and pre_dedup.get("candidate_count", 0) > 0
    and pre_dedup.get("memory_unit_count", 0) > 0
    and len(pre_dedup.get("calls", [])) > 0
    and persisted.get("count", 0) > 0
    and persisted.get("count") == len(persisted.get("memory_units", []))
    and len(retrieval.get("queries", [])) == 1
    and retrieval["queries"][0].get("storage_recall_call_count") == 1
    and retrieval["queries"][0].get("storage_recall_wall_ms", 0) > 0
    and retrieval["queries"][0].get("memory_retrieval_e2e_wall_ms", 0) > 0
    and artifact_manifest.get("storage_recall_call_count") == 1
    and len(api_rows) == 6
    and api_categories.count("answer") == 3
    and api_categories.count("judge") == 3
    and all(row.get("status") == "success" for row in api_rows)
    and all(row.get("empty_response") is False for row in api_rows)
    and all(
        row.get("max_tokens")
        == (answer_max_tokens if row.get("category") == "answer" else judge_max_tokens)
        for row in api_rows
    )
    and bool(attempt_manifest.get("query_id"))
    and len(attempt_manifest.get("files", {})) == 6
    and manifest_hashes_valid
)
raise SystemExit(0 if ok else 1)
