"""Low-level SQLite read-only inspection, response validation, and audit cross-checks."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.model_access.llm_stage import parse_stage, protocol_issue

_EVICT_KEY_CHUNK_SIZE = 500
_PROVENANCE_COLUMNS = frozenset({"upstream_id", "provider_model", "orig_upstream_elapsed_ms"})


@dataclass(frozen=True)
class CacheScanOptions:
    """Filter and validation options for ``scan_cache``."""

    audit_paths: Sequence[str | Path] = ()
    stage: str = ""
    upstream_id: str = ""
    provider_model: str = ""
    after_ts: int | None = None
    before_ts: int | None = None
    limit_dirty: int = 200


@dataclass(frozen=True)
class CacheEvictOptions:
    """Selector and confirmation options for ``evict_cache_keys``."""

    cache_keys: Sequence[str] = ()
    upstream_id: str = ""
    provider_model: str = ""
    after_ts: int | None = None
    before_ts: int | None = None
    confirm: bool = False


@dataclass(frozen=True)
class StoredCacheRow:
    """Unpacked row from ``llm_responses`` normalized across schema versions."""

    key_bytes: bytes
    codec: str
    blob: bytes
    expected_sha256: bytes
    raw_size: int
    created_at: int
    upstream_id: str
    provider_model: str
    orig_upstream_elapsed_ms: float | None

    @property
    def key_hex(self) -> str:
        return self.key_bytes.hex()

    @property
    def body_sha256_hex(self) -> str:
        return self.expected_sha256.hex()


def iter_audit_files(paths: Sequence[str | Path]) -> list[Path]:
    """Resolve explicit audit files or recursively discover audit logs under directories."""
    found: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        path = Path(raw).resolve()
        if path.is_file():
            if path not in seen:
                seen.add(path)
                found.append(path)
            continue
        if not path.is_dir():
            continue
        for pattern in ("api_audit.jsonl", "llm-audit.jsonl"):
            for item in sorted(path.rglob(pattern)):
                resolved = item.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
    return found


def open_readonly_cache(cache_db: str | Path) -> tuple[sqlite3.Connection, bool]:
    """Open SQLite cache strictly read-only and detect v2 provenance columns."""
    path = Path(cache_db).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"cache database not found: {path}")
    connection = sqlite3.connect(
        f"{path.as_uri()}?mode=ro",
        uri=True,
        isolation_level=None,
    )
    try:
        connection.execute("PRAGMA query_only=ON")
        cols = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(llm_responses)").fetchall()
        }
        has_provenance = _PROVENANCE_COLUMNS.issubset(cols)
        return connection, has_provenance
    except Exception:
        connection.close()
        raise


def lookup_row_metadata(
    connection: sqlite3.Connection,
    has_provenance: bool,
    cache_key_hex: str,
) -> dict[str, Any] | None:
    """Return provenance metadata for one ``cache_key`` hex string if present."""
    try:
        key_bytes = bytes.fromhex(cache_key_hex)
    except ValueError:
        return None
    if has_provenance:
        row = connection.execute(
            """
            SELECT created_at, raw_size, upstream_id, provider_model, orig_upstream_elapsed_ms
            FROM llm_responses
            WHERE cache_key = ?
            """,
            (key_bytes,),
        ).fetchone()
        if row is None:
            return None
        return {
            "created_at": int(row[0] or 0),
            "raw_size": int(row[1] or 0),
            "upstream_id": str(row[2] or ""),
            "provider_model": str(row[3] or ""),
            "orig_upstream_elapsed_ms": (float(row[4]) if row[4] is not None else None),
        }
    row = connection.execute(
        """
        SELECT created_at, raw_size
        FROM llm_responses
        WHERE cache_key = ?
        """,
        (key_bytes,),
    ).fetchone()
    if row is None:
        return None
    return {
        "created_at": int(row[0] or 0),
        "raw_size": int(row[1] or 0),
        "upstream_id": "",
        "provider_model": "",
        "orig_upstream_elapsed_ms": None,
    }


def iter_cache_rows(
    connection: sqlite3.Connection,
    *,
    has_provenance: bool,
) -> sqlite3.Cursor:
    """Return a streaming cursor over ``llm_responses``."""
    if has_provenance:
        return connection.execute(
            """
            SELECT cache_key, response_codec, response_blob, response_sha256,
                   raw_size, created_at, upstream_id, provider_model,
                   orig_upstream_elapsed_ms
            FROM llm_responses
            """
        )
    return connection.execute(
        """
        SELECT cache_key, response_codec, response_blob, response_sha256,
               raw_size, created_at
        FROM llm_responses
        """
    )


def unpack_cache_row(raw_row: Sequence[Any], *, has_provenance: bool) -> StoredCacheRow:
    """Unpack a raw SQLite row tuple into ``StoredCacheRow``."""
    if has_provenance:
        upstream_id = str(raw_row[6] or "")
        provider_model = str(raw_row[7] or "")
        orig_elapsed = float(raw_row[8]) if raw_row[8] is not None else None
    else:
        upstream_id = ""
        provider_model = ""
        orig_elapsed = None
    return StoredCacheRow(
        key_bytes=bytes(raw_row[0]),
        codec=str(raw_row[1] or ""),
        blob=bytes(raw_row[2]),
        expected_sha256=bytes(raw_row[3]),
        raw_size=int(raw_row[4] or 0),
        created_at=int(raw_row[5] or 0),
        upstream_id=upstream_id,
        provider_model=provider_model,
        orig_upstream_elapsed_ms=orig_elapsed,
    )


def row_matches_filters(row: StoredCacheRow, options: CacheScanOptions) -> bool:
    """Return True when ``row`` passes all configured scan filters."""
    if options.upstream_id and row.upstream_id != options.upstream_id:
        return False
    if options.provider_model and row.provider_model != options.provider_model:
        return False
    if options.after_ts is not None and row.created_at < int(options.after_ts):
        return False
    return not (options.before_ts is not None and row.created_at > int(options.before_ts))


def _validate_choices(choices: Sequence[Any], stage: str) -> tuple[str, list[str]]:
    contents: list[str] = []
    parsed_stage = parse_stage(stage) if stage else None
    for choice in choices:
        if not isinstance(choice, Mapping):
            return "response_choice_not_object", []
        finish_reason = str(choice.get("finish_reason", "") or "").strip().lower()
        if finish_reason in {"length", "content_filter"}:
            return f"response_finish_reason_{finish_reason}", []
        message = choice.get("message")
        if not isinstance(message, Mapping):
            return "response_message_missing", []
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            return "response_content_empty", []
        contents.append(content)
        if parsed_stage is not None:
            issue = protocol_issue(parsed_stage, content)
            if issue:
                return f"protocol_issue:{issue}", contents
    return "", contents


def validate_stored_response(
    row: StoredCacheRow,
    *,
    stage: str = "",
) -> tuple[str, list[str]]:
    """Decompress, hash-verify, JSON-parse, and optionally stage-validate a cached response."""
    if row.codec != "zlib-v1":
        return f"unsupported_codec:{row.codec}", []
    try:
        body = zlib.decompress(row.blob)
    except zlib.error:
        return "zlib_decompress_error", []
    if len(body) != row.raw_size:
        return "raw_size_mismatch", []
    if hashlib.sha256(body).digest() != row.expected_sha256:
        return "response_sha256_mismatch", []
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "response_body_not_json", []
    if not isinstance(payload, Mapping):
        return "response_body_not_object", []
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return "response_choices_missing", []
    return _validate_choices(choices, stage)


def collect_audit_protocol_issue_keys(
    audit_paths: Sequence[str | Path],
) -> dict[str, list[dict[str, Any]]]:
    """Index audit entries with ``protocol_issue`` by lowercase ``cache_key_sha256``."""
    flagged: dict[str, list[dict[str, Any]]] = {}
    for path in iter_audit_files(audit_paths):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, Mapping):
                    continue
                issue = str(row.get("protocol_issue") or "").strip()
                key_hex = str(row.get("cache_key_sha256") or "").strip().lower()
                if not issue or not key_hex:
                    continue
                flagged.setdefault(key_hex, []).append(
                    {
                        "stage": str(row.get("stage") or ""),
                        "protocol_issue": issue,
                        "query_id": str(row.get("query_id") or ""),
                        "sample_id": str(row.get("sample") or row.get("sample_id") or ""),
                        "cache_status": str(row.get("cache_status") or ""),
                        "response_body_sha256": str(row.get("response_body_sha256") or "")
                        .strip()
                        .lower(),
                    }
                )
    return flagged


def active_audit_hits_for_row(
    audit_hits: Sequence[Mapping[str, Any]],
    *,
    current_body_sha256: str,
    stored_contents: Sequence[str],
) -> list[dict[str, Any]]:
    """Filter historical audit protocol issues down to those still matching the stored row."""
    active: list[dict[str, Any]] = []
    for hit in audit_hits:
        recorded_sha = str(hit.get("response_body_sha256") or "").strip().lower()
        if recorded_sha:
            if recorded_sha == current_body_sha256:
                active.append(dict(hit))
            continue
        hit_stage = str(hit.get("stage") or "").strip()
        if hit_stage and stored_contents:
            try:
                parsed_stage = parse_stage(hit_stage)
            except ValueError:
                active.append(dict(hit))
                continue
            if any(protocol_issue(parsed_stage, text) for text in stored_contents):
                active.append(dict(hit))
            continue
        active.append(dict(hit))
    return active


def normalize_key_hexes(keys: Iterable[str]) -> list[bytes]:
    """Validate and deduplicate 64-hex SHA-256 cache keys into raw 32-byte values."""
    result: list[bytes] = []
    seen: set[bytes] = set()
    for raw in keys:
        text = str(raw or "").strip().lower()
        if not text:
            continue
        try:
            key_bytes = bytes.fromhex(text)
        except ValueError as exc:
            raise ValueError(f"invalid cache_key_sha256 hex: {text!r}") from exc
        if len(key_bytes) != 32:
            raise ValueError(f"cache_key_sha256 must be 64 hex characters, got {len(text)}")
        if key_bytes not in seen:
            seen.add(key_bytes)
            result.append(key_bytes)
    return result


def select_matching_keys(
    connection: sqlite3.Connection,
    normalized_keys: Sequence[bytes],
    options: CacheEvictOptions,
) -> list[bytes]:
    """Query ``llm_responses`` for cache keys matching ``normalized_keys`` and filters."""
    base_clauses: list[str] = []
    base_params: list[Any] = []
    if options.upstream_id:
        base_clauses.append("upstream_id = ?")
        base_params.append(options.upstream_id)
    if options.provider_model:
        base_clauses.append("provider_model = ?")
        base_params.append(options.provider_model)
    if options.after_ts is not None:
        base_clauses.append("created_at >= ?")
        base_params.append(int(options.after_ts))
    if options.before_ts is not None:
        base_clauses.append("created_at <= ?")
        base_params.append(int(options.before_ts))

    matched: list[bytes] = []
    matched_seen: set[bytes] = set()
    if normalized_keys:
        for offset in range(0, len(normalized_keys), _EVICT_KEY_CHUNK_SIZE):
            chunk = normalized_keys[offset : offset + _EVICT_KEY_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            clauses = [f"cache_key IN ({placeholders})", *base_clauses]
            params = [*chunk, *base_params]
            where_sql = " AND ".join(clauses)
            rows = connection.execute(
                f"SELECT cache_key FROM llm_responses WHERE {where_sql}",
                params,
            ).fetchall()
            _append_unique_keys(rows, matched, matched_seen)
    else:
        where_sql = " AND ".join(base_clauses)
        rows = connection.execute(
            f"SELECT cache_key FROM llm_responses WHERE {where_sql}",
            base_params,
        ).fetchall()
        _append_unique_keys(rows, matched, matched_seen)
    return matched


def _append_unique_keys(
    rows: Sequence[Sequence[Any]],
    matched: list[bytes],
    matched_seen: set[bytes],
) -> None:
    for row in rows:
        key_bytes = bytes(row[0])
        if key_bytes not in matched_seen:
            matched_seen.add(key_bytes)
            matched.append(key_bytes)


__all__ = [
    "CacheEvictOptions",
    "CacheScanOptions",
    "StoredCacheRow",
    "active_audit_hits_for_row",
    "collect_audit_protocol_issue_keys",
    "iter_audit_files",
    "iter_cache_rows",
    "lookup_row_metadata",
    "normalize_key_hexes",
    "open_readonly_cache",
    "row_matches_filters",
    "select_matching_keys",
    "unpack_cache_row",
    "validate_stored_response",
]
