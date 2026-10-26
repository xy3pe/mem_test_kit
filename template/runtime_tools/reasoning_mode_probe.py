#!/usr/bin/env python3
import json
import sys
import uuid
from pathlib import Path

import httpx


if len(sys.argv) != 4:
    raise SystemExit(
        "usage: reasoning_mode_probe.py PORT OUTPUT_FILE MODEL"
    )

records = []
for mode, token in (
    ("extract_thinking", "mem2-extract"),
    ("answer_judge_thinking", "mem2-qa"),
):
    response = httpx.post(
        f"http://127.0.0.1:{int(sys.argv[1])}/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Mem2-Correlation-Id": uuid.uuid4().hex,
            "X-Mem2-Request-Timeout-Ms": "300000",
        },
        json={
            "model": sys.argv[3],
            "messages": [{"role": "user", "content": "Compute 37*43; reply with only the number."}],
            "temperature": 0,
            "max_tokens": 256,
        },
        timeout=300,
    )
    response.raise_for_status()
    body = response.json()
    usage = body.get("usage") or {}
    reasoning = int(
        usage.get("reasoning_tokens")
        or (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        or 0
    )
    records.append({"mode": mode, "status": response.status_code, "reasoning_tokens": reasoning})
Path(sys.argv[2]).write_text(json.dumps(records, indent=2) + "\n")
if any(record["reasoning_tokens"] <= 0 for record in records):
    raise SystemExit(1)
