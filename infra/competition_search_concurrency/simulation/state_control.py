#!/usr/bin/env python3
"""Test-only controls for the isolated Phase 20 API state volume."""

from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

STATE_DIR = Path(os.environ["E2E_STATE_DIR"])
LEDGER_PATH = STATE_DIR / "requests.sqlite3"
DIAGNOSTIC_PATH = Path(os.environ["E2E_DIAGNOSTIC_LOG"])


def _read_payload(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0"))
    value = json.loads(handler.rfile.read(length).decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("request body must be a JSON object")
    return value


def _write_json(
    handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]
) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(body)


def _summary() -> dict[str, Any]:
    if not LEDGER_PATH.exists():
        return {"ready": False}
    with sqlite3.connect(f"file:{LEDGER_PATH}?mode=ro", uri=True) as database:
        users = database.execute(
            "SELECT user_id, generation, dirty FROM users ORDER BY user_id"
        ).fetchall()
        requests = database.execute(
            "SELECT COUNT(*), SUM(done), SUM(dirty_placeholder) FROM ("
            "SELECT done, 0 AS dirty_placeholder FROM requests)"
        ).fetchone()
    return {
        "ready": True,
        "user_count": len(users),
        "dirty_user_count": sum(1 for row in users if row[2]),
        "users": [
            {"user_id": row[0], "generation": row[1], "dirty": row[2]}
            for row in users
        ],
        "request_count": requests[0],
        "done_count": requests[1] or 0,
    }


def _mark_dirty(user_id: str) -> None:
    if not LEDGER_PATH.exists():
        raise RuntimeError("ledger is not ready")
    with sqlite3.connect(LEDGER_PATH, timeout=10) as database:
        cursor = database.execute(
            "UPDATE users SET dirty=1 WHERE user_id=?", (user_id,)
        )
        if cursor.rowcount != 1:
            raise KeyError("unknown user")


def _diagnostics_summary() -> dict[str, Any]:
    stages: Counter[str] = Counter()
    events: Counter[str] = Counter()
    llm_starts = 0
    single_input_llm_starts = 0
    entries = 0
    if not DIAGNOSTIC_PATH.exists():
        return {
            "entries": 0,
            "stages": {},
            "events": {},
            "llm_chat_starts": 0,
            "llm_chat_starts_input_count_1": 0,
        }
    with DIAGNOSTIC_PATH.open("r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            entries += 1
            stage = str(row.get("stage") or "")
            event = str(row.get("event") or "")
            stages[stage] += 1
            events[event] += 1
            if stage == "llm.chat" and event == "start":
                llm_starts += 1
                if row.get("input_count") == 1:
                    single_input_llm_starts += 1
    return {
        "entries": entries,
        "stages": dict(stages),
        "events": dict(events),
        "llm_chat_starts": llm_starts,
        "llm_chat_starts_input_count_1": single_input_llm_starts,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "phase20-state-control/1"

    def do_GET(self) -> None:
        try:
            if self.path == "/health":
                _write_json(self, 200, {"status": "ok"})
                return
            if self.path == "/summary":
                _write_json(self, 200, _summary())
                return
            if self.path == "/diagnostics/summary":
                _write_json(self, 200, _diagnostics_summary())
                return
            _write_json(self, 404, {"error": "not found"})
        except Exception as exc:
            _write_json(self, 503, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:
        try:
            if self.path == "/dirty":
                payload = _read_payload(self)
                user_id = payload.get("user_id")
                if not isinstance(user_id, str) or not user_id:
                    raise ValueError("user_id must be a non-empty string")
                _mark_dirty(user_id)
                _write_json(self, 200, {"ok": True, "user_id": user_id})
                return
            if self.path == "/diagnostics/reset":
                DIAGNOSTIC_PATH.parent.mkdir(parents=True, exist_ok=True)
                DIAGNOSTIC_PATH.write_text("", encoding="utf-8")
                _write_json(self, 200, {"ok": True})
                return
            _write_json(self, 404, {"error": "not found"})
        except KeyError as exc:
            _write_json(self, 404, {"error": str(exc)})
        except Exception as exc:
            _write_json(self, 400, {"error": f"{type(exc).__name__}: {exc}"})

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    ThreadingHTTPServer(("0.0.0.0", 18082), Handler).serve_forever()


if __name__ == "__main__":
    main()
