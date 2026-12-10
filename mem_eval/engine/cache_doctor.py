"""Read-only diagnostics, explicit offline eviction, and CLI for SQLite LLM response caches."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text
from mem_eval.engine.cache_doctor_checks import (
    CacheEvictOptions,
    CacheScanOptions,
    active_audit_hits_for_row,
    collect_audit_protocol_issue_keys,
    iter_audit_files,
    iter_cache_rows,
    lookup_row_metadata,
    normalize_key_hexes,
    open_readonly_cache,
    row_matches_filters,
    select_matching_keys,
    unpack_cache_row,
    validate_stored_response,
)
from mem_eval.model_access.llm_stage import parse_stage


@dataclass(frozen=True)
class _TraceContext:
    target_query: str
    target_sample: str
    connection: sqlite3.Connection | None
    has_provenance: bool


def _record_stage_summary(
    by_stage: dict[str, dict[str, int]],
    stage: str,
    cache_status: str,
    issue: str,
) -> None:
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


def _row_matches_trace(row: Mapping[str, Any], ctx: _TraceContext) -> bool:
    if row.get("event") != "model_call_attempt":
        return False
    if ctx.target_query and str(row.get("query_id") or "") != ctx.target_query:
        return False
    row_sample = str(row.get("sample") or row.get("sample_id") or "")
    return not (ctx.target_sample and row_sample != ctx.target_sample)


def _trace_audit_file(
    path: Path,
    ctx: _TraceContext,
    attempts: list[dict[str, Any]],
    by_stage: dict[str, dict[str, int]],
) -> int:
    malformed_rows = 0
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                malformed_rows += 1
                continue
            if not isinstance(row, Mapping) or not _row_matches_trace(row, ctx):
                continue
            stage = str(row.get("stage") or "unknown")
            cache_status = str(row.get("cache_status") or "unknown")
            cache_action = str(row.get("gateway_cache_action") or "default")
            issue = str(row.get("protocol_issue") or "")
            cache_key_sha256 = str(row.get("cache_key_sha256") or "")
            cache_row = (
                lookup_row_metadata(ctx.connection, ctx.has_provenance, cache_key_sha256)
                if ctx.connection is not None and cache_key_sha256
                else None
            )
            attempts.append(
                {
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
                    "gateway_upstream_elapsed_ms": row.get("gateway_upstream_elapsed_ms"),
                    "cache_row": cache_row,
                }
            )
            _record_stage_summary(by_stage, stage, cache_status, issue)
    return malformed_rows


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

    files = iter_audit_files(audit_paths)
    connection: sqlite3.Connection | None = None
    has_provenance = False
    if cache_db is not None:
        connection, has_provenance = open_readonly_cache(cache_db)

    ctx = _TraceContext(
        target_query=target_query,
        target_sample=target_sample,
        connection=connection,
        has_provenance=has_provenance,
    )
    attempts: list[dict[str, Any]] = []
    by_stage: dict[str, dict[str, int]] = {}
    malformed_rows = 0
    try:
        for path in files:
            malformed_rows += _trace_audit_file(path, ctx, attempts, by_stage)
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


def scan_cache(
    cache_db: str | Path,
    options: CacheScanOptions | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Read-only scan of llm_responses for corruption, protocol issues, and provenance stats."""
    if options is not None and overrides:
        raise ValueError("pass either options or keyword overrides, not both")
    opts = options if options is not None else CacheScanOptions(**overrides)
    if opts.stage:
        parse_stage(opts.stage)
    connection, has_provenance = open_readonly_cache(cache_db)
    audit_flagged = collect_audit_protocol_issue_keys(opts.audit_paths)

    total_rows = 0
    matched_rows = 0
    provenance_counts: Counter[tuple[str, str]] = Counter()
    reason_counts: Counter[str] = Counter()
    dirty_rows: list[dict[str, Any]] = []
    all_dirty_keys: list[str] = []
    min_created_at: int | None = None
    max_created_at: int | None = None
    max_dirty = max(0, int(opts.limit_dirty))

    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        for raw_row in iter_cache_rows(connection, has_provenance=has_provenance):
            total_rows += 1
            row = unpack_cache_row(raw_row, has_provenance=has_provenance)
            if not row_matches_filters(row, opts):
                continue
            matched_rows += 1
            provenance_counts[(row.upstream_id, row.provider_model)] += 1
            min_created_at = (
                row.created_at if min_created_at is None else min(min_created_at, row.created_at)
            )
            max_created_at = (
                row.created_at if max_created_at is None else max(max_created_at, row.created_at)
            )
            reason, stored_contents = validate_stored_response(row, stage=opts.stage)
            raw_audit_hits = audit_flagged.get(row.key_hex, ())
            active_audit_hits = (
                active_audit_hits_for_row(
                    raw_audit_hits,
                    current_body_sha256=row.body_sha256_hex,
                    stored_contents=stored_contents,
                )
                if raw_audit_hits
                else []
            )
            if not reason and active_audit_hits:
                reason = f"audit_protocol_issue:{active_audit_hits[0]['protocol_issue']}"
            if reason:
                reason_counts[reason] += 1
                all_dirty_keys.append(row.key_hex)
                if len(dirty_rows) < max_dirty:
                    dirty_rows.append(
                        {
                            "cache_key_sha256": row.key_hex,
                            "reason": reason,
                            "created_at": row.created_at,
                            "upstream_id": row.upstream_id,
                            "provider_model": row.provider_model,
                            "orig_upstream_elapsed_ms": row.orig_upstream_elapsed_ms,
                            "audit_matches": list(active_audit_hits),
                        }
                    )
    finally:
        connection.close()

    sorted_provenance = sorted(
        provenance_counts.items(),
        key=lambda item: (-item[1], item[0]),
    )
    return {
        "cache_db": str(Path(cache_db).resolve()),
        "schema_version": version,
        "has_provenance_columns": has_provenance,
        "total_rows": total_rows,
        "matched_rows": matched_rows,
        "dirty_count": sum(reason_counts.values()),
        "dirty_reason_counts": dict(sorted(reason_counts.items())),
        "created_at_range": {"min": min_created_at, "max": max_created_at},
        "provenance_breakdown": [
            {"upstream_id": up, "provider_model": pm, "row_count": count}
            for (up, pm), count in sorted_provenance
        ],
        "dirty_rows": dirty_rows,
        "dirty_rows_truncated": len(all_dirty_keys) > len(dirty_rows),
        "dirty_keys": all_dirty_keys,
    }


def _has_evict_selector(normalized_keys: Sequence[bytes], opts: CacheEvictOptions) -> bool:
    if normalized_keys or opts.upstream_id or opts.provider_model:
        return True
    return opts.after_ts is not None or opts.before_ts is not None


def _delete_matched_keys(cache_db: Path, matched: Sequence[bytes]) -> int:
    writer = sqlite3.connect(
        cache_db.as_uri(),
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
        return max(0, writer.total_changes - before_changes)
    except Exception:
        with suppress(sqlite3.Error):
            writer.rollback()
        raise
    finally:
        writer.close()


def evict_cache_keys(
    cache_db: str | Path,
    options: CacheEvictOptions | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Offline eviction of matched cache keys. Defaults to dry-run unless confirm=True."""
    if options is not None and overrides:
        raise ValueError("pass either options or keyword overrides, not both")
    opts = options if options is not None else CacheEvictOptions(**overrides)
    normalized_keys = normalize_key_hexes(opts.cache_keys)
    if not _has_evict_selector(normalized_keys, opts):
        raise ValueError(
            "evict requires at least one selector (cache_keys, upstream_id, "
            "provider_model, after_ts, or before_ts)"
        )

    connection, has_provenance = open_readonly_cache(cache_db)
    try:
        if (opts.upstream_id or opts.provider_model) and not has_provenance:
            raise ValueError(
                "cache database is schema v1 without upstream_id/provider_model columns"
            )
        matched = select_matching_keys(connection, normalized_keys, opts)
    finally:
        connection.close()

    resolved_db = Path(cache_db).resolve()
    deleted_count = _delete_matched_keys(resolved_db, matched) if opts.confirm and matched else 0
    return {
        "cache_db": str(resolved_db),
        "dry_run": not opts.confirm,
        "matched_count": len(matched),
        "deleted_count": deleted_count,
        "sample_keys": [key.hex() for key in matched[:20]],
    }


def _load_keys_file(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        return [line.strip() for line in text.splitlines() if line.strip()]
    if isinstance(parsed, dict) and isinstance(parsed.get("dirty_keys"), list):
        return [str(item) for item in parsed["dirty_keys"]]
    if isinstance(parsed, list):
        return [str(item) for item in parsed]
    raise ValueError(f"unsupported keys file format: {path}")


def _add_provenance_filter_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--upstream-id", default="", help="Filter by upstream_id.")
    parser.add_argument("--provider-model", default="", help="Filter by provider_model.")
    parser.add_argument("--after-ts", type=int, default=None, help="Filter created_at >= unix ts.")
    parser.add_argument("--before-ts", type=int, default=None, help="Filter created_at <= unix ts.")


def _add_trace_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    trace_p = sub.add_parser(
        "trace",
        help="Trace one query_id/sample_id across audit logs and optional cache DB.",
    )
    trace_p.add_argument(
        "--audit",
        action="append",
        required=True,
        help="Path to api_audit.jsonl or a directory containing audit files (repeatable).",
    )
    trace_p.add_argument("--query-id", default="", help="Target query_id.")
    trace_p.add_argument("--sample-id", default="", help="Target sample_id.")
    trace_p.add_argument("--cache-db", default=None, help="Optional read-only SQLite cache DB.")


def _add_scan_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    scan_p = sub.add_parser(
        "scan",
        help="Scan llm_responses read-only for corrupt/protocol-invalid rows and provenance stats.",
    )
    scan_p.add_argument("--cache-db", required=True, help="SQLite cache DB path.")
    scan_p.add_argument(
        "--audit", action="append", default=[], help="Optional audit file/directory."
    )
    scan_p.add_argument("--stage", default="", help="Optional LLMStage for protocol validation.")
    _add_provenance_filter_args(scan_p)
    scan_p.add_argument("--limit-dirty", type=int, default=200, help="Max dirty rows returned.")
    scan_p.add_argument("--output-keys", default="", help="Optional output path for dirty keys.")


def _add_evict_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    evict_p = sub.add_parser(
        "evict",
        help="Dry-run or explicitly evict matched keys from an offline SQLite cache DB.",
    )
    evict_p.add_argument("--cache-db", required=True, help="SQLite cache DB path.")
    evict_p.add_argument("--key", action="append", default=[], help="Explicit 64-hex cache key.")
    evict_p.add_argument(
        "--keys-file", default="", help="File with newline keys or a scan JSON report."
    )
    _add_provenance_filter_args(evict_p)
    evict_p.add_argument(
        "--confirm-evict",
        action="store_true",
        help="Actually delete matched rows (defaults to dry-run when omitted).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for ``trace``, ``scan``, and ``evict`` subcommands."""
    parser = argparse.ArgumentParser(
        description="Read-only LLM cache provenance doctor and explicit offline evictor."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_trace_subparser(sub)
    _add_scan_subparser(sub)
    _add_evict_subparser(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for cache diagnostics and explicit offline eviction."""
    args = build_parser().parse_args(argv)
    if args.command == "trace":
        result = trace_sample(
            args.audit,
            query_id=args.query_id,
            sample_id=args.sample_id,
            cache_db=args.cache_db,
        )
    elif args.command == "scan":
        result = scan_cache(
            args.cache_db,
            CacheScanOptions(
                audit_paths=args.audit,
                stage=args.stage,
                upstream_id=args.upstream_id,
                provider_model=args.provider_model,
                after_ts=args.after_ts,
                before_ts=args.before_ts,
                limit_dirty=args.limit_dirty,
            ),
        )
        if args.output_keys:
            keys_text = "\n".join(result["dirty_keys"]) + ("\n" if result["dirty_keys"] else "")
            atomic_write_text(Path(args.output_keys), keys_text)
    elif args.command == "evict":
        keys = list(args.key)
        if args.keys_file:
            keys.extend(_load_keys_file(Path(args.keys_file)))
        result = evict_cache_keys(
            args.cache_db,
            CacheEvictOptions(
                cache_keys=keys,
                upstream_id=args.upstream_id,
                provider_model=args.provider_model,
                after_ts=args.after_ts,
                before_ts=args.before_ts,
                confirm=bool(args.confirm_evict),
            ),
        )
    else:
        raise ValueError(f"unknown command: {args.command}")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


__all__ = [
    "CacheEvictOptions",
    "CacheScanOptions",
    "build_parser",
    "evict_cache_keys",
    "main",
    "scan_cache",
    "trace_sample",
]

if __name__ == "__main__":
    sys.exit(main())
