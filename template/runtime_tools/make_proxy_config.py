#!/usr/bin/env python3
"""Create the per-run proxy runtime config without leaking key values."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def read_keys(path: str | Path) -> list[str]:
    keys = [
        line.strip()
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not keys:
        raise ValueError(f"no API keys in {path}")
    if len(keys) != len(set(keys)):
        raise ValueError(f"duplicate API key in {path}")
    return keys


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--chat-key-file", required=True)
    parser.add_argument("--embed-key-file", required=True)
    parser.add_argument("--llm-concurrency", type=int, default=20)
    parser.add_argument("--bge-concurrency", type=int, default=128)
    parser.add_argument("--rpm-limit", type=int, default=2000)
    parser.add_argument("--tpm-limit", type=int, default=500000)
    parser.add_argument("--rate-limit-scope", choices=("shared", "per_token"), default="per_token")
    args = parser.parse_args()

    payload = {
        "schema_version": 1,
        "revision": 1,
        "llm": {
            "api_keys": read_keys(args.chat_key_file),
            "max_upstream_concurrency": args.llm_concurrency,
            "rate_limit_cooldown_seconds": 60,
            "quota_reset_time": "00:00",
            "quota_reset_timezone": "Asia/Shanghai",
            "quota_fallback_probe_interval_seconds": 3600,
        },
        "embedding": {
            "api_keys": read_keys(args.embed_key_file),
            "max_upstream_concurrency": args.bge_concurrency,
            "rpm_limit": args.rpm_limit,
            "tpm_limit": args.tpm_limit,
            "rate_limit_scope": args.rate_limit_scope,
            "rate_limit_cooldown_seconds": 30,
        },
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, output)


if __name__ == "__main__":
    main()
