#!/usr/bin/env python3
import json
import sys
from pathlib import Path

import httpx


records = []
for mode, port, token in (
    ("extract_no_thinking", int(sys.argv[1]), "mem2-extract"),
    ("answer_judge_thinking", int(sys.argv[2]), "mem2-qa"),
):
    response = httpx.post(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "model": "Qwen3.7-Max",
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
Path(sys.argv[3]).write_text(json.dumps(records, indent=2) + "\n")
if records[0]["reasoning_tokens"] != 0 or records[1]["reasoning_tokens"] <= 0:
    raise SystemExit(1)
