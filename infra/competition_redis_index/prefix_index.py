"""Operational CLI for the competition Redis prefix index."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

try:
    from .redis_kv import (
        INDEX_KEY_PREFIX,
        INDEX_STATE_KEY,
        SCOPE_REGISTRY_KEY,
        canonical_index_state,
        index_key_from_scope_json,
        index_state_key,
        is_reserved_index_key,
        parse_index_state,
        scope_index_key,
        scope_json_bytes,
        scope_registry_key,
    )
except ImportError:
    from jiuwen_memory.storage.kv_impl.redis_kv import (
        INDEX_KEY_PREFIX,
        INDEX_STATE_KEY,
        SCOPE_REGISTRY_KEY,
        canonical_index_state,
        index_key_from_scope_json,
        index_state_key,
        is_reserved_index_key,
        parse_index_state,
        scope_index_key,
        scope_json_bytes,
        scope_registry_key,
    )


def _redis_client(url: str):
    import redis

    return redis.Redis.from_url(url, decode_responses=False)


def _decode_scope_segment(value: str) -> str:
    return "" if value == "_" else value


def parse_payload_key(raw: bytes):
    from jiuwen_memory.common.type_def import Scope

    if is_reserved_index_key(raw):
        return None
    try:
        key = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError("business Redis key is not UTF-8") from exc
    parts = key.split(":", 5)
    if len(parts) != 6:
        return None
    org, space, user, agent, session, logical_key = parts
    scope = Scope(
        org=_decode_scope_segment(org),
        space=_decode_scope_segment(space),
        user=_decode_scope_segment(user),
        agent=_decode_scope_segment(agent),
        session=_decode_scope_segment(session),
    )
    return scope, logical_key, key


def _feed(digest, value: bytes) -> None:
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def _payload_snapshot(client, batch_size: int) -> dict:
    records = []
    for raw in client.scan_iter(match="*", count=batch_size):
        parsed = parse_payload_key(raw)
        if parsed is not None:
            records.append((raw, parsed[0], parsed[1]))
    records.sort(key=lambda item: item[0])

    key_digest = hashlib.sha256()
    value_digest = hashlib.sha256()
    expiry_digest = hashlib.sha256()
    for raw, _scope, _logical in records:
        _feed(key_digest, raw)

    expiring = 0
    for start in range(0, len(records), batch_size):
        batch = records[start:start + batch_size]
        pipeline = client.pipeline(transaction=False)
        for raw, _scope, _logical in batch:
            pipeline.get(raw)
            pipeline.pexpiretime(raw)
        replies = pipeline.execute()
        for index, (raw, _scope, _logical) in enumerate(batch):
            value = replies[index * 2]
            expires_at = replies[index * 2 + 1]
            if value is None or expires_at == -2:
                raise RuntimeError("business payload disappeared during audit")
            _feed(value_digest, raw)
            _feed(value_digest, hashlib.sha256(value).digest())
            _feed(expiry_digest, raw)
            _feed(expiry_digest, str(expires_at).encode("ascii"))
            if expires_at >= 0:
                expiring += 1

    return {
        "payload_key_count": len(records),
        "payload_key_manifest_sha256": key_digest.hexdigest(),
        "payload_value_manifest_sha256": value_digest.hexdigest(),
        "payload_expiry_manifest_sha256": expiry_digest.hexdigest(),
        "expiring_key_count": expiring,
    }


def _expected_index(client, batch_size: int):
    expected: dict[bytes, list[bytes]] = defaultdict(list)
    count = 0
    for raw in client.scan_iter(match="*", count=batch_size):
        parsed = parse_payload_key(raw)
        if parsed is None:
            continue
        scope, logical_key, _full_key = parsed
        expected[scope_json_bytes(scope)].append(logical_key.encode("utf-8"))
        count += 1
    for members in expected.values():
        members.sort()
    return expected, count


def _verify_expected(client, expected: dict[bytes, list[bytes]], count: int) -> dict:
    registered = set(client.smembers(scope_registry_key()))
    expected_scopes = set(expected)
    missing_scopes = expected_scopes - registered
    extra_scopes = registered - expected_scopes
    missing_members = 0
    extra_members = 0
    for scope_json, expected_members in expected.items():
        index_key = index_key_from_scope_json(scope_json)
        actual = client.zrangebylex(index_key, min=b"-", max=b"+")
        if actual != expected_members:
            expected_set = set(expected_members)
            actual_set = set(actual)
            missing_members += len(expected_set - actual_set)
            extra_members += len(actual_set - expected_set)
    expected_index_keys = {
        index_key_from_scope_json(scope_json) for scope_json in expected
    }
    actual_index_keys = {
        key.decode("utf-8")
        for key in client.scan_iter(match=f"{INDEX_KEY_PREFIX}*", count=1000)
    }
    missing_indexes = expected_index_keys - actual_index_keys
    extra_indexes = actual_index_keys - expected_index_keys
    result = {
        "payload_key_count": count,
        "scope_count": len(expected),
        "registry_scope_count": len(registered),
        "missing_scope_count": len(missing_scopes),
        "extra_scope_count": len(extra_scopes),
        "missing_member_count": missing_members,
        "extra_member_count": extra_members,
        "missing_index_count": len(missing_indexes),
        "extra_index_count": len(extra_indexes),
        "ok": not any(
            (
                missing_scopes,
                extra_scopes,
                missing_members,
                extra_members,
                missing_indexes,
                extra_indexes,
            )
        ),
    }
    if not result["ok"]:
        raise RuntimeError(
            "prefix index verification failed: "
            + json.dumps(result, sort_keys=True)
        )
    return result


def _delete_reserved(client, batch_size: int) -> int:
    deleted = 0
    pipeline = client.pipeline(transaction=False)
    pipeline.delete(index_state_key(), scope_registry_key())
    deleted += sum(pipeline.execute())
    batch = []
    for key in client.scan_iter(match=f"{INDEX_KEY_PREFIX}*", count=batch_size):
        batch.append(key)
        if len(batch) >= batch_size:
            pipeline = client.pipeline(transaction=False)
            for item in batch:
                pipeline.unlink(item)
            deleted += sum(pipeline.execute())
            batch = []
    if batch:
        pipeline = client.pipeline(transaction=False)
        for item in batch:
            pipeline.unlink(item)
        deleted += sum(pipeline.execute())
    return deleted


def backfill(client, batch_size: int) -> dict:
    _delete_reserved(client, batch_size)
    expected: dict[bytes, list[bytes]] = defaultdict(list)
    count = 0
    pipeline = client.pipeline(transaction=False)
    pending = 0
    for raw in client.scan_iter(match="*", count=batch_size):
        parsed = parse_payload_key(raw)
        if parsed is None:
            continue
        scope, logical_key, _full_key = parsed
        scope_json = scope_json_bytes(scope)
        logical_bytes = logical_key.encode("utf-8")
        expected[scope_json].append(logical_bytes)
        pipeline.zadd(scope_index_key(scope), {logical_bytes: 0})
        pipeline.sadd(scope_registry_key(), scope_json)
        count += 1
        pending += 2
        if pending >= batch_size:
            pipeline.execute()
            pipeline = client.pipeline(transaction=False)
            pending = 0
    if pending:
        pipeline.execute()
    for members in expected.values():
        members.sort()
    result = _verify_expected(client, expected, count)
    client.set(index_state_key(), canonical_index_state(count))
    result["state"] = "complete"
    return result


def verify(client, batch_size: int) -> dict:
    state = parse_index_state(client.get(index_state_key()))
    expected, count = _expected_index(client, batch_size)
    result = _verify_expected(client, expected, count)
    result["state_payload_key_count"] = state.payload_key_count
    return result


def storage_audit(client, volume_path: str | None) -> dict:
    memory_info = client.info("memory")
    memory = {
        key: memory_info[key]
        for key in (
            "used_memory",
            "used_memory_human",
            "used_memory_dataset",
            "used_memory_overhead",
        )
        if key in memory_info
    }
    persistence_info = client.info("persistence")
    persistence = {
        key: persistence_info[key]
        for key in (
            "aof_enabled",
            "aof_current_size",
            "aof_base_size",
            "rdb_last_bgsave_status",
        )
        if key in persistence_info
    }

    payload_count = 0
    reserved_count = 0
    for raw in client.scan_iter(match="*", count=1000):
        if is_reserved_index_key(raw):
            reserved_count += 1
        elif parse_payload_key(raw) is not None:
            payload_count += 1

    volume = {"path": volume_path, "supported": False}
    if volume_path:
        path = Path(volume_path)
        if path.exists():
            stat = os.statvfs(path)
            volume = {
                "path": volume_path,
                "supported": True,
                "total_bytes": stat.f_blocks * stat.f_frsize,
                "available_bytes": stat.f_bavail * stat.f_frsize,
                "used_bytes": (stat.f_blocks - stat.f_bfree) * stat.f_frsize,
            }
    return {
        "memory": memory,
        "persistence": persistence,
        "dbsize": client.dbsize(),
        "payload_key_count": payload_count,
        "reserved_index_key_count": reserved_count,
        "volume": volume,
    }


def _manifest_rows(db: sqlite3.Connection, sql: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    count = 0
    for row in db.execute(sql):
        canonical = json.dumps(
            list(row), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        _feed(digest, canonical)
        count += 1
    return digest.hexdigest(), count


def ledger_audit(state_dir: str) -> dict:
    path = Path(state_dir) / "requests.sqlite3"
    if not path.is_file():
        raise RuntimeError(f"ledger does not exist: {path}")
    uri = f"file:{path}?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        settings_hash, settings_count = _manifest_rows(
            db, "SELECT key, value FROM settings ORDER BY key"
        )
        users_hash, users_count = _manifest_rows(
            db, "SELECT user_id, generation, dirty FROM users ORDER BY user_id"
        )
        requests_hash, requests_count = _manifest_rows(
            db,
            "SELECT seq, user_id, request_id, digest, payload, done "
            "FROM requests ORDER BY seq",
        )
        done_zero = db.execute(
            "SELECT COUNT(*) FROM requests WHERE done=0"
        ).fetchone()[0]
        stored_fingerprint = db.execute(
            "SELECT value FROM settings WHERE key='fingerprint'"
        ).fetchone()
    finally:
        db.close()
    if stored_fingerprint is None:
        raise RuntimeError("ledger fingerprint setting is missing")
    return {
        "fingerprint": stored_fingerprint[0],
        "settings_manifest_sha256": settings_hash,
        "settings_count": settings_count,
        "users_manifest_sha256": users_hash,
        "users_count": users_count,
        "requests_manifest_sha256": requests_hash,
        "requests_count": requests_count,
        "done_zero_count": done_zero,
    }


class _RuntimeStub:
    api = None

    def close(self, wait: bool = True) -> None:
        return None


def fingerprint_audit(state_dir: str, config_path: str) -> dict:
    ledger = ledger_audit(state_dir)
    from aml_adapter.backend import Mem2Backend

    with patch.dict(os.environ, {"AML_DIAGNOSTIC_LOG": ""}), patch(
        "jiuwen_memory.api.assemble_runtime", return_value=_RuntimeStub()
    ):
        backend = Mem2Backend(
            config_path,
            os.environ.get("AML_NAMESPACE", "aml-text-v1"),
            fidelity=os.environ.get("AML_EXTRACTION_FIDELITY", "false").lower()
            == "true",
            smoke=os.environ.get("AML_LOCAL_SMOKE", "false").lower() == "true",
        )
    computed = backend.fingerprint
    result = {
        "computed_fingerprint": computed,
        "ledger_fingerprint": ledger["fingerprint"],
        "match": computed == ledger["fingerprint"],
    }
    if not result["match"]:
        raise RuntimeError(json.dumps(result, sort_keys=True))
    return result


def reset_index(client, batch_size: int, confirmed: bool) -> dict:
    if not confirmed:
        raise RuntimeError(
            "reset-index requires --confirm-reserved-index-only"
        )
    deleted = _delete_reserved(client, batch_size)
    return {"deleted_reserved_keys": deleted, "state": "reset"}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    def redis_command(name: str):
        child = subparsers.add_parser(name)
        child.add_argument("--redis-url", required=True)
        child.add_argument("--batch-size", type=int, default=1000)
        return child

    redis_command("backfill")
    redis_command("verify")
    storage = redis_command("storage-audit")
    storage.add_argument("--volume-path", default=None)
    reset = redis_command("reset-index")
    reset.add_argument(
        "--confirm-reserved-index-only", action="store_true", required=True
    )

    payload_audit = redis_command("payload-audit")
    payload_audit.add_argument("--output", default=None)

    ledger = subparsers.add_parser("ledger-audit")
    ledger.add_argument("--state-dir", required=True)

    fingerprint = subparsers.add_parser("fingerprint-audit")
    fingerprint.add_argument("--state-dir", required=True)
    fingerprint.add_argument("--config", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "ledger-audit":
            result = ledger_audit(args.state_dir)
        elif args.command == "fingerprint-audit":
            result = fingerprint_audit(args.state_dir, args.config)
        else:
            client = _redis_client(args.redis_url)
            if args.command == "backfill":
                result = backfill(client, args.batch_size)
            elif args.command == "verify":
                result = verify(client, args.batch_size)
            elif args.command == "storage-audit":
                result = storage_audit(client, args.volume_path)
            elif args.command == "reset-index":
                result = reset_index(
                    client, args.batch_size, args.confirm_reserved_index_only
                )
            elif args.command == "payload-audit":
                result = _payload_snapshot(client, args.batch_size)
                if args.output:
                    Path(args.output).write_text(
                        json.dumps(result, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
            else:
                raise RuntimeError(f"unsupported command: {args.command}")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
