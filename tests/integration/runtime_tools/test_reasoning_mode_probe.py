from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[3]
PROBE = ROOT / "template/runtime_tools/reasoning_mode_probe.py"


class _ProbeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests: list[dict[str, Any]] = []

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        self.requests.append(json.loads(self.rfile.read(length)))
        body = json.dumps(
            {
                "choices": [
                    {
                        "message": {"content": "1"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"completion_tokens": 1},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ReasoningModeProbeTests(unittest.TestCase):
    def test_glm52_disabled_thinking_uses_literal_extra_body(self) -> None:
        _ProbeHandler.requests = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "probe.json"
            environment = dict(os.environ)
            environment.update(
                {
                    "EXTRACT_REASONING_EFFORT": "",
                    "EXTRACT_THINKING_ENABLED": "false",
                    "ANSWER_JUDGE_REASONING_EFFORT": "",
                    "ANSWER_JUDGE_THINKING_ENABLED": "false",
                }
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    str(PROBE),
                    str(server.server_port),
                    str(output),
                    "GLM-5.2",
                    "GLM-5.2",
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            records = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(len(_ProbeHandler.requests), 2)
        self.assertEqual(len(records), 2)
        for payload in _ProbeHandler.requests:
            self.assertEqual(
                payload.get("extra_body"),
                {"thinking": {"type": "disabled"}},
            )
            self.assertNotIn("thinking", payload)
            self.assertNotIn("reasoning_effort", payload)
            self.assertNotIn("enable_thinking", payload)
        self.assertTrue(all(record["ok"] for record in records))


if __name__ == "__main__":
    unittest.main()
