"""JSON/JSONL I/O, canonical fixture loading, and subject-type detection helpers."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from mem_eval.metrics.failure_diagnosis import extract_gold_events
from mem_eval_workbench.reporting.formatters import as_dict, redact_public_text
from mem_eval_workbench.reporting.report_models import QuestionInfo


def read_json(path: Path) -> Any:
    """Read and parse a UTF-8 JSON file."""
    return json.loads(path.read_text(encoding="utf-8"))


def safe_read_json(path: Path, default: Any = None) -> Any:
    """Read a JSON file returning ``default`` on I/O or decode failure."""
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    """Yield valid JSON object rows from a JSONL file."""
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                yield item


def normalize_run_date(raw: Any, fallback: str) -> str:
    """Extract leading ``YYYY-MM-DD`` or fall back."""
    text = str(raw or "").strip()
    if len(text) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    return fallback


def parse_iso_dt(value: str | None) -> datetime | None:
    """Parse an ISO-8601 datetime string (accepting trailing ``Z``)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def load_canonical_fixtures(
    canonical_dir: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load canonical history and query fixture JSON files."""
    histories: dict[str, dict[str, Any]] = {}
    queries: dict[str, dict[str, Any]] = {}
    for path in sorted((canonical_dir / "histories").glob("*.json")):
        doc = read_json(path)
        histories[str(doc["history"]["history_id"])] = doc
    for path in sorted((canonical_dir / "queries").glob("*.json")):
        doc = read_json(path)
        queries[str(doc["query"]["query_id"])] = doc
    return histories, queries


def questions_from_docs(
    query_docs: Mapping[str, Mapping[str, Any]],
    history_docs: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[QuestionInfo, ...]:
    """Build ``QuestionInfo`` tuples with gold evidence extracted from histories."""
    items: list[QuestionInfo] = []
    for qid in sorted(query_docs):
        doc = query_docs[qid]
        q = doc["query"]
        ev = q.get("evaluation") or {}
        hid = str(q["history_id"])
        evidence_ids = tuple(str(x) for x in (q.get("evidence_event_ids") or ()) if str(x))
        answer_sessions = tuple(str(x) for x in (q.get("answer_session_ids") or ()) if str(x))
        gold_events = extract_gold_events(
            (history_docs or {}).get(hid),
            evidence_ids,
            answer_sessions,
            sanitize=redact_public_text,
        )
        items.append(
            QuestionInfo(
                query_id=qid,
                source_id=str(doc["source_id"]),
                history_id=hid,
                canonical_family=str(q.get("canonical_family", "")),
                raw_family=str(q.get("raw_family", "")),
                question=str(q.get("question", "")),
                question_time=str(q.get("question_time") or ""),
                reference_answers=tuple(str(x) for x in (ev.get("reference_answers") or ())),
                rubric_items=tuple(str(x) for x in (ev.get("rubric_items") or ())),
                options=tuple(str(x) for x in (ev.get("answer_options") or ())),
                evidence_event_ids=evidence_ids,
                answer_session_ids=answer_sessions,
                gold_events=gold_events,
            )
        )
    return tuple(items)


def is_jiuwen_sut_name(name: str) -> bool:
    """Return True when a SUT identifier refers to Jiuwen / Agent Memory."""
    norm = name.strip().lower()
    return (
        not norm
        or norm in {"jiuwen", "agent_memory", "baseline"}
        or norm.startswith(("jiuwen-", "jiuwen_"))
    )


def load_master_native_identity(root: Path) -> dict[str, Any]:
    """Load master-native identity/manifest JSON when present."""
    for candidate in (
        root / "method-identity.json",
        root / "identity.json",
        root / "runtime" / "identity.json",
        root / "runtime" / "method-identity.json",
    ):
        doc = safe_read_json(candidate)
        if isinstance(doc, Mapping) and (
            isinstance(doc.get("method_manifest"), Mapping)
            or isinstance(doc.get("release_identity"), Mapping)
        ):
            return dict(doc)
    return {}


def is_canonical_run_dir(run_dir: Path) -> bool:
    """Return True if ``run_dir`` has canonical evaluation artifacts."""
    canonical = run_dir / "artifacts" / "canonical"
    if (canonical / "query-results").is_dir():
        return True
    return (
        (canonical / "selection.json").is_file()
        and (canonical / "histories").is_dir()
        and not (run_dir / "scores").is_dir()
    )


def detect_subject_type(run_dir: Path) -> str:
    """Detect whether ``run_dir`` belongs to ``agent_memory`` or a ``competitor``."""
    spec = as_dict(safe_read_json(run_dir / "run-spec.json", {}))
    subj_type = as_dict(spec.get("subject")).get("subject_type")
    if subj_type in {"agent_memory", "competitor"}:
        return str(subj_type)
    if is_canonical_run_dir(run_dir):
        native_id = load_master_native_identity(run_dir)
        mem = as_dict(as_dict(native_id.get("method_manifest")).get("memory"))
        mem_id = str(mem.get("memory_id", "")).strip()
        if mem_id and not is_jiuwen_sut_name(mem_id):
            return "competitor"
        hb_dir = run_dir / "artifacts" / "canonical" / "history-builds"
        if hb_dir.is_dir():
            for hb_path in sorted(hb_dir.glob("*.json")):
                hb_doc = as_dict(safe_read_json(hb_path, {}))
                sut_kind = str(as_dict(hb_doc.get("sut_spec")).get("kind", "")).strip()
                if sut_kind and not is_jiuwen_sut_name(sut_kind):
                    return "competitor"
        return "agent_memory"
    if (run_dir / "identity.json").is_file() or (run_dir / "scores").is_dir():
        return "competitor"
    return "agent_memory"


def mcp_report_rows(subject: Mapping[str, Any]) -> list[list[str]]:
    """Return extra metadata rows when a run used MCP Streamable HTTP mode."""
    if subject.get("access_mode") != "mcp":
        return []
    calls = as_dict(subject.get("mcp_calls"))
    succeeded = as_dict(calls.get("succeeded"))
    return [
        ["接入方式", "MCP 独立服务 · Streamable HTTP"],
        ["运行时发现工具数", str(calls.get("available_tools", 0))],
        ["成功工具调用", " · ".join(f"{k} × {n}" for k, n in succeeded.items()) or "无记录"],
    ]
