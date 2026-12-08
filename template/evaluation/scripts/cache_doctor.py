"""Thin CLI for read-only LLM cache provenance tracing, scanning, and explicit eviction."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from ..control.cache_doctor import evict_cache_keys, scan_cache, trace_sample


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only LLM cache provenance doctor and explicit offline evictor."
    )
    sub = parser.add_subparsers(dest="command", required=True)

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
    trace_p.add_argument(
        "--cache-db",
        default=None,
        help="Optional SQLite cache DB path (opened strictly read-only).",
    )

    scan_p = sub.add_parser(
        "scan",
        help="Scan llm_responses read-only for corrupt/protocol-invalid rows and provenance stats.",
    )
    scan_p.add_argument("--cache-db", required=True, help="SQLite cache DB path.")
    scan_p.add_argument(
        "--audit",
        action="append",
        default=[],
        help="Optional audit file/directory to cross-reference protocol_issue rows.",
    )
    scan_p.add_argument(
        "--stage",
        default="",
        help="Optional LLMStage name to run protocol_issue validation against stored content.",
    )
    scan_p.add_argument("--upstream-id", default="", help="Filter by upstream_id.")
    scan_p.add_argument(
        "--provider-model", default="", help="Filter by provider_model."
    )
    scan_p.add_argument(
        "--after-ts", type=int, default=None, help="Filter created_at >= unix timestamp."
    )
    scan_p.add_argument(
        "--before-ts", type=int, default=None, help="Filter created_at <= unix timestamp."
    )
    scan_p.add_argument(
        "--limit-dirty",
        type=int,
        default=200,
        help="Maximum dirty rows returned in JSON output.",
    )
    scan_p.add_argument(
        "--output-keys",
        default="",
        help="Optional output path to write dirty cache_key_sha256 lines.",
    )

    evict_p = sub.add_parser(
        "evict",
        help="Dry-run or explicitly evict matched keys from an offline SQLite cache DB.",
    )
    evict_p.add_argument("--cache-db", required=True, help="SQLite cache DB path.")
    evict_p.add_argument(
        "--key",
        action="append",
        default=[],
        help="Explicit 64-hex cache_key_sha256 to evict (repeatable).",
    )
    evict_p.add_argument(
        "--keys-file",
        default="",
        help="Optional file containing newline-separated keys or a scan JSON report.",
    )
    evict_p.add_argument("--upstream-id", default="", help="Filter by upstream_id.")
    evict_p.add_argument(
        "--provider-model", default="", help="Filter by provider_model."
    )
    evict_p.add_argument(
        "--after-ts", type=int, default=None, help="Filter created_at >= unix timestamp."
    )
    evict_p.add_argument(
        "--before-ts", type=int, default=None, help="Filter created_at <= unix timestamp."
    )
    evict_p.add_argument(
        "--confirm-evict",
        action="store_true",
        help="Actually delete matched rows (defaults to dry-run when omitted).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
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
            audit_paths=args.audit,
            stage=args.stage,
            upstream_id=args.upstream_id,
            provider_model=args.provider_model,
            after_ts=args.after_ts,
            before_ts=args.before_ts,
            limit_dirty=args.limit_dirty,
        )
        if args.output_keys:
            out_path = Path(args.output_keys)
            out_path.write_text(
                "\n".join(result["dirty_keys"])
                + ("\n" if result["dirty_keys"] else ""),
                encoding="utf-8",
            )
    elif args.command == "evict":
        keys = list(args.key)
        if args.keys_file:
            keys.extend(_load_keys_file(Path(args.keys_file)))
        result = evict_cache_keys(
            args.cache_db,
            cache_keys=keys,
            upstream_id=args.upstream_id,
            provider_model=args.provider_model,
            after_ts=args.after_ts,
            before_ts=args.before_ts,
            confirm=bool(args.confirm_evict),
        )
    else:
        raise ValueError(f"unknown command: {args.command}")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
