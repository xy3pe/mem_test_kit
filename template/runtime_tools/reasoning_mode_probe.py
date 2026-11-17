#!/usr/bin/env python3
import json
import os
import sys
import uuid
from pathlib import Path

import httpx


if len(sys.argv) != 5:
    raise SystemExit(
        "usage: reasoning_mode_probe.py PORT OUTPUT_FILE EXTRACT_MODEL ANSWER_JUDGE_MODEL"
    )

port, output, extract_model, answer_judge_model = sys.argv[1:]
records = []


def disabled_thinking_extra(model):
    if model.casefold().startswith("qwen"):
        return {"enable_thinking": False}
    if model.strip().casefold() == "glm-5.2":
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    return {"thinking": {"type": "disabled"}}


def probe(mode, local_token, model, extra, expected_reasoning):
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": "Compute 37*43; reply with only the number.",
            }
        ],
        "temperature": 0,
        "max_tokens": 256,
        **extra,
    }
    response = httpx.post(
        f"http://127.0.0.1:{int(port)}/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {local_token}",
            "X-Mem2-Correlation-Id": uuid.uuid4().hex,
            "X-Mem2-Request-Timeout-Ms": "300000",
        },
        json=payload,
        timeout=300,
    )
    response.raise_for_status()
    body = response.json()
    usage = body.get("usage") or {}
    reasoning_tokens = int(
        usage.get("reasoning_tokens")
        or (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        or 0
    )
    content = str(
        ((body.get("choices") or [{}])[0].get("message") or {}).get("content")
        or ""
    )
    ok = reasoning_tokens == expected_reasoning
    if expected_reasoning == 0 and not content.strip():
        ok = False
    records.append(
        {
            "mode": mode,
            "model": model,
            "status": response.status_code,
            "reasoning_tokens": reasoning_tokens,
            "expected_reasoning_tokens": expected_reasoning,
            "content_chars": len(content),
            "ok": ok,
        }
    )


extract_reasoning = os.environ.get("EXTRACT_REASONING_EFFORT", "").strip()
if extract_reasoning:
    probe(
        "extract_reasoning",
        "mem2-extract",
        extract_model,
        {"reasoning_effort": extract_reasoning},
        None,
    )
elif os.environ.get("EXTRACT_THINKING_ENABLED", "true") == "false":
    probe(
        "extract_thinking_disabled",
        "mem2-extract",
        extract_model,
        disabled_thinking_extra(extract_model),
        0,
    )

answer_reasoning = os.environ.get("ANSWER_JUDGE_REASONING_EFFORT", "").strip()
thinking_enabled = os.environ.get("ANSWER_JUDGE_THINKING_ENABLED", "").strip()
if answer_reasoning:
    probe(
        "answer_judge_reasoning",
        "mem2-qa",
        answer_judge_model,
        {"reasoning_effort": answer_reasoning},
        None,
    )
elif thinking_enabled == "false":
    probe(
        "answer_judge_thinking_disabled",
        "mem2-qa",
        answer_judge_model,
        disabled_thinking_extra(answer_judge_model),
        0,
    )

for record in records:
    if record["expected_reasoning_tokens"] is None:
        record["ok"] = record["reasoning_tokens"] > 0
        record["expected_reasoning_tokens"] = "positive"

Path(output).write_text(json.dumps(records, indent=2) + "\n")
if not records or any(not record["ok"] for record in records):
    raise SystemExit(1)
