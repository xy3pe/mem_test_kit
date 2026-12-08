"""Read-only diagnostics and explicit offline eviction for SQLite LLM response caches."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..model_access.llm_stage import parse_stage, protocol_issue


def _iter_audit_files(paths: Sequence[str | Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        path = Path(raw).resolve()
        if path.is_file():
            if path not in seen:
                seen.add(path)
                found.append(path)
        elif path.is_dir():
            for pattern in ("api_audit.jsonl", "llm-audit.jsonl"):
                for item in sorted(path.rglob(pattern)):
                    resolved = item.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        found.append(resolved)
    return found


def _open_readonly_cache(cache_db: str | Path) -> tuple[sqlite3.Connection, bool]:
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
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(llm_responses)"
            ).fetchall()
        }
        has_provenance = {
            "upstream_id",
            "provider_model",
            "orig_upstream_elapsed_ms",
        }.issubset(cols)
        return connection, has_provenance
    except Exception:
        connection.close()
        raise


def _lookup_row_metadata(
    connection: sqlite3.Connection,
    has_provenance: bool,
    cache_key_hex: str,
) -> dict[str, Any] | None:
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
            "orig_upstream_elapsed_ms": (
                float(row[4]) if row[4] is not None else None
            ),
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


def trace_sample(
    audit_paths: Sequence[str | Path],
    *,
    query_id: str = "",
    sample_id: str = "",
    cache_db: str | Path | None = None,
) -> dict[str, Any]:
    """Trace all model attempts for a query_id/sample_id with optional cache row provenance."""
    target_query = str(query_id or "").strip()
    target_sample = str(sample_id or "").strip()
    if not target_query and not target_sample:
        raise ValueError("at least one of query_id or sample_id must be non-empty")

    files = _iter_audit_files(audit_paths)
    connection: sqlite3.Connection | None = None
    has_provenance = False
    if cache_db is not None:
        connection, has_provenance = _open_readonly_cache(cache_db)

    attempts: list[dict[str, Any]] = []
    by_stage: dict[str, dict[str, int]] = {}
    malformed_rows = 0
    try:
        for path in files:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        malformed_rows += 1
                        continue
                    if (
                        not isinstance(row, Mapping)
                        or row.get("event") != "model_call_attempt"
                    ):
                        continue
                    if target_query and str(row.get("query_id") or "") != target_query:
                        continue
                    row_sample = str(row.get("sample") or row.get("sample_id") or "")
                    if target_sample and row_sample != target_sample:
                        continue
                    stage = str(row.get("stage") or "unknown")
                    cache_status = str(row.get("cache_status") or "unknown")
                    cache_action = str(row.get("gateway_cache_action") or "default")
                    issue = str(row.get("protocol_issue") or "")
                    cache_key_sha256 = str(row.get("cache_key_sha256") or "")
                    cache_row = (
                        _lookup_row_metadata(
                            connection, has_provenance, cache_key_sha256
                        )
                        if (connection is not None and cache_key_sha256)
                        else None
                    )
                    entry = {
                        "audit_file": str(path),
                        "stage": stage,
                        "status": str(row.get("status") or ""),
                        "attempt": row.get("attempt"),
                        "model": str(row.get("model") or ""),
                        "cache_status": cache_status,
                        "cache_action": cache_action,
                        "cache_key_sha256": cache_key_sha256,
                        "protocol_issue": issue,
                        "elapsed_ms": row.get("elapsed_ms"),
                        "gateway_upstream_elapsed_ms": row.get(
                            "gateway_upstream_elapsed_ms"
                        ),
                        "cache_row": cache_row,
                    }
                    attempts.append(entry)
                    summary = by_stage.setdefault(
                        stage,
                        {
                            "attempts": 0,
                            "hits": 0,
                            "misses": 0,
                            "bypasses": 0,
                            "protocol_issues": 0,
                        },
                    )
                    summary["attempts"] += 1
                    if cache_status == "hit":
                        summary["hits"] += 1
                    elif cache_status == "miss":
                        summary["misses"] += 1
                    elif cache_status == "bypass":
                        summary["bypasses"] += 1
                    if issue:
                        summary["protocol_issues"] += 1
    finally:
        if connection is not None:
            connection.close()

    return {
        "query_id": target_query,
        "sample_id": target_sample,
        "audit_file_count": len(files),
        "malformed_row_count": malformed_rows,
        "attempt_count": len(attempts),
        "by_stage": dict(sorted(by_stage.items())),
        "attempts": attempts,
    }


def _validate_stored_response(
    *,
    codec: str,
    blob: bytes,
    expected_sha256: bytes,
    expected_size: int,
    stage: str = "",
) -> tuple[str, list[str]]:
    if codec != "zlib-v1":
        return f"unsupported_codec:{codec}", []
    try:
        body = zlib.decompress(blob)
    except zlib.error:
        return "zlib_decompress_error", []
    if len(body) != int(expected_size):
        return "raw_size_mismatch", []
    if hashlib.sha256(body).digest() != bytes(expected_sha256):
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
    contents: list[str] = []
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
        if stage:
            parsed_stage = parse_stage(stage)
            issue = protocol_issue(parsed_stage, content)
            if issue:
                return f"protocol_issue:{issue}", contents
    return "", contents


def _collect_audit_protocol_issue_keys(
    audit_paths: Sequence[str | Path],
) -> dict[str, list[dict[str, Any]]]:
    flagged: dict[str, list[dict[str, Any]]] = {}
    for path in _iter_audit_files(audit_paths):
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
                        "sample_id": str(
                            row.get("sample") or row.get("sample_id") or ""
                        ),
                        "cache_status": str(row.get("cache_status") or ""),
                        "response_body_sha256": str(
                            row.get("response_body_sha256") or ""
                        )
                        .strip()
                        .lower(),
                    }
                )
    return flagged


def _active_audit_hits_for_row(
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


def scan_cache(
    cache_db: str | Path,
    *,
    audit_paths: Sequence[str | Path] = (),
    stage: str = "",
    upstream_id: str = "",
    provider_model: str = "",
    after_ts: int | None = None,
    before_ts: int | None = None,
    limit_dirty: int = 200,
) -> dict[str, Any]:
    """Read-only scan of llm_responses for corruption, protocol issues, and provenance stats."""
    if stage:
        parse_stage(stage)
    connection, has_provenance = _open_readonly_cache(cache_db)
    audit_flagged = _collect_audit_protocol_issue_keys(audit_paths)

    total_rows = 0
    matched_rows = 0
    provenance_counts: Counter[tuple[str, str]] = Counter()
    reason_counts: Counter[str] = Counter()
    dirty_rows: list[dict[str, Any]] = []
    all_dirty_keys: list[str] = []
    min_created_at: int | None = None
    max_created_at: int | None = None

    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if has_provenance:
            cursor = connection.execute(
                """
                SELECT cache_key, response_codec, response_blob, response_sha256,
                       raw_size, created_at, upstream_id, provider_model,
                       orig_upstream_elapsed_ms
                FROM llm_responses
                """
            )
        else:
            cursor = connection.execute(
                """
                SELECT cache_key, response_codec, response_blob, response_sha256,
                       raw_size, created_at
                FROM llm_responses
                """
            )
        for raw_row in cursor:
            total_rows += 1
            if has_provenance:
                (
                    key_bytes,
                    codec,
                    blob,
                    expected_sha256,
                    raw_size,
                    created_at,
                    row_upstream_id,
                    row_provider_model,
                    orig_elapsed_ms,
                ) = raw_row
            else:
                (
                    key_bytes,
                    codec,
                    blob,
                    expected_sha256,
                    raw_size,
                    created_at,
                ) = raw_row
                row_upstream_id = ""
                row_provider_model = ""
                orig_elapsed_ms = None
            created_int = int(created_at or 0)
            up_str = str(row_upstream_id or "")
            pm_str = str(row_provider_model or "")
            if upstream_id and up_str != upstream_id:
                continue
            if provider_model and pm_str != provider_model:
                continue
            if after_ts is not None and created_int < int(after_ts):
                continue
            if before_ts is not None and created_int > int(before_ts):
                continue
            matched_rows += 1
            provenance_counts[(up_str, pm_str)] += 1
            min_created_at = (
                created_int
                if min_created_at is None
                else min(min_created_at, created_int)
            )
            max_created_at = (
                created_int
                if max_created_at is None
                else max(max_created_at, created_int)
            )
            key_hex = bytes(key_bytes).hex()
            current_body_sha256 = bytes(expected_sha256).hex()
            reason, stored_contents = _validate_stored_response(
                codec=str(codec or ""),
                blob=bytes(blob),
                expected_sha256=bytes(expected_sha256),
                expected_size=int(raw_size or 0),
                stage=stage,
            )
            raw_audit_hits = audit_flagged.get(key_hex, ())
            active_audit_hits = (
                _active_audit_hits_for_row(
                    raw_audit_hits,
                    current_body_sha256=current_body_sha256,
                    stored_contents=stored_contents,
                )
                if raw_audit_hits
                else []
            )
            if not reason and active_audit_hits:
                reason = (
                    f"audit_protocol_issue:{active_audit_hits[0]['protocol_issue']}"
                )
            if reason:
                reason_counts[reason] += 1
                all_dirty_keys.append(key_hex)
                if len(dirty_rows) < max(0, int(limit_dirty)):
                    dirty_rows.append(
                        {
                            "cache_key_sha256": key_hex,
                            "reason": reason,
                            "created_at": created_int,
                            "upstream_id": up_str,
                            "provider_model": pm_str,
                            "orig_upstream_elapsed_ms": (
                                float(orig_elapsed_ms)
                                if orig_elapsed_ms is not None
                                else None
                            ),
                            "audit_matches": list(active_audit_hits),
                        }
                    )
    finally:
        connection.close()

    return {
        "cache_db": str(Path(cache_db).resolve()),
        "schema_version": version,
        "has_provenance_columns": has_provenance,
        "total_rows": total_rows,
        "matched_rows": matched_rows,
        "dirty_count": sum(reason_counts.values()),
        "dirty_reason_counts": dict(sorted(reason_counts.items())),
        "created_at_range": {
            "min": min_created_at,
            "max": max_created_at,
        },
        "provenance_breakdown": [
            {
                "upstream_id": up,
                "provider_model": pm,
                "row_count": count,
            }
            for (up, pm), count in sorted(
                provenance_counts.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "dirty_rows": dirty_rows,
        "dirty_rows_truncated": len(all_dirty_keys) > len(dirty_rows),
        "dirty_keys": all_dirty_keys,
    }


def _normalize_key_hexes(keys: Iterable[str]) -> list[bytes]:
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
            raise ValueError(
                f"cache_key_sha256 must be 64 hex characters, got {len(text)}"
            )
        if key_bytes not in seen:
            seen.add(key_bytes)
            result.append(key_bytes)
    return result


_EVICT_KEY_CHUNK_SIZE = 500


def evict_cache_keys(
    cache_db: str | Path,
    *,
    cache_keys: Sequence[str] = (),
    upstream_id: str = "",
    provider_model: str = "",
    after_ts: int | None = None,
    before_ts: int | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Offline eviction of matched cache keys. Defaults to dry-run unless confirm=True."""
    normalized_keys = _normalize_key_hexes(cache_keys)
    has_filter = bool(
        normalized_keys
        or upstream_id
        or provider_model
        or after_ts is not None
        or before_ts is not None
    )
    if not has_filter:
        raise ValueError(
            "evict requires at least one selector (cache_keys, upstream_id, "
            "provider_model, after_ts, or before_ts)"
        )

    connection, has_provenance = _open_readonly_cache(cache_db)
    try:
        if (upstream_id or provider_model) and not has_provenance:
            raise ValueError(
                "cache database is schema v1 without upstream_id/provider_model columns"
            )
        base_clauses: list[str] = []
        base_params: list[Any] = []
        if upstream_id:
            base_clauses.append("upstream_id = ?")
            base_params.append(upstream_id)
        if provider_model:
            base_clauses.append("provider_model = ?")
            base_params.append(provider_model)
        if after_ts is not None:
            base_clauses.append("created_at >= ?")
            base_params.append(int(after_ts))
        if before_ts is not None:
            base_clauses.append("created_at <= ?")
            base_params.append(int(before_ts))

        matched: list[bytes] = []
        matched_seen: set[bytes] = set()
        if normalized_keys:
            for offset in range(0, len(normalized_keys), _EVICT_KEY_CHUNK_SIZE):
                chunk = normalized_keys[offset : offset + _EVICT_KEY_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                clauses = [f"cache_key IN ({placeholders})", *base_clauses]
                params = [*chunk, *base_params]
                where_sql = " AND ".join(clauses)
                for row in connection.execute(
                    f"SELECT cache_key FROM llm_responses WHERE {where_sql}",
                    params,
                ).fetchall():
                    key_bytes = bytes(row[0])
                    if key_bytes not in matched_seen:
                        matched_seen.add(key_bytes)
                        matched.append(key_bytes)
        else:
            where_sql = " AND ".join(base_clauses)
            for row in connection.execute(
                f"SELECT cache_key FROM llm_responses WHERE {where_sql}",
                base_params,
            ).fetchall():
                key_bytes = bytes(row[0])
                if key_bytes not in matched_seen:
                    matched_seen.add(key_bytes)
                    matched.append(key_bytes)
    finally:
        connection.close()

    deleted_count = 0
    if confirm and matched:
        path = Path(cache_db).resolve()
        writer = sqlite3.connect(
            path.as_uri(),
            uri=True,
            timeout=30.0,
            isolation_level=None,
        )
        try:
            writer.execute("PRAGMA busy_timeout=30000")
            writer.execute("BEGIN IMMEDIATE")
            before_changes = writer.total_changes
            writer.executemany(
                "DELETE FROM llm_responses WHERE cache_key = ?",
                [(key,) for key in matched],
            )
            writer.commit()
            deleted_count = max(0, writer.total_changes - before_changes)
        except Exception:
            try:
                writer.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            writer.close()

    return {
        "cache_db": str(Path(cache_db).resolve()),
        "dry_run": not confirm,
        "matched_count": len(matched),
        "deleted_count": deleted_count,
        "sample_keys": [key.hex() for key in matched[:20]],
    }


__all__ = [
    "evict_cache_keys",
    "scan_cache",
    "trace_sample",
]
