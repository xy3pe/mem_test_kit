#!/usr/bin/env python3
"""Run one LoCoMo QA through the server runner without Docker or model access."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading

from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlparse


MODEL = "GLM-5.2"
MEMOS_MODEL = "GLM-5.2"
EMBEDDING_MODEL = "BAAI/bge-m3"
DEFAULT_SERVER_ROOT = "/home/agent-memory/benchmark/locomo/agent-memory"


class _FakeMemOSServer:
    def __init__(self) -> None:
        self.added_messages: list[dict[str, Any]] = []
        self.status_requests = 0
        self.wait_requests = 0
        self.search_requests: list[dict[str, Any]] = []
        self._scheduler_released = False
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def _handler(self):
        simulation = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path != "/product/scheduler/status":
                    self._json({"message": "not found"}, status=404)
                    return
                query = parse_qs(parsed.query)
                if not query.get("user_id"):
                    self._json({"message": "user_id is required"}, status=400)
                    return
                simulation.status_requests += 1
                status = (
                    "completed" if simulation._scheduler_released else "waiting"
                )
                self._json(
                    {
                        "message": "success",
                        "data": [
                            {
                                "task_id": f"task-{index}",
                                "status": status,
                            }
                            for index in range(1, len(simulation.added_messages) + 1)
                        ],
                    }
                )

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/product/scheduler/wait":
                    simulation.wait_requests += 1
                    simulation._scheduler_released = True
                    self._json(
                        {
                            "message": "idle",
                            "data": {"timed_out": False},
                        }
                    )
                    return
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    payload = json.loads(self.rfile.read(length))
                except json.JSONDecodeError:
                    self._json({"message": "invalid JSON"}, status=400)
                    return
                if parsed.path == "/product/add":
                    simulation._handle_add(payload)
                    self._json(
                        {
                            "message": "Memory added successfully",
                            "data": [
                                {"id": f"memory-{index}"}
                                for index in range(
                                    len(simulation.added_messages)
                                    - len(payload.get("messages", [])) + 1,
                                    len(simulation.added_messages) + 1,
                                )
                            ],
                        }
                    )
                    return
                if parsed.path == "/product/search":
                    simulation.search_requests.append(payload)
                    self._json(
                        {
                            "message": "Search completed successfully",
                            "data": {
                                "text_mem": [
                                    {
                                        "memories": [
                                            {
                                                "id": "memory-1",
                                                "memory": (
                                                    "The user moved to Hangzhou."
                                                ),
                                                "metadata": {
                                                    "relativity": 0.97,
                                                    "sources": [
                                                        {
                                                            "chat_time": (
                                                                "2023-05-08T00:00:01"
                                                                "+00:00"
                                                            )
                                                        }
                                                    ],
                                                },
                                            }
                                        ]
                                    }
                                ],
                                "pref_string": "",
                            },
                        }
                    )
                    return
                self._json({"message": "not found"}, status=404)

            def _json(self, payload: Mapping[str, Any], *, status: int = 200) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return Handler

    def _handle_add(self, payload: Mapping[str, Any]) -> None:
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ValueError("fake MemOS add requires at least one message")
        user_id = payload.get("user_id")
        if not isinstance(user_id, str) or not user_id.startswith("locomo_exp_user_0_"):
            raise ValueError("fake MemOS add received an unexpected user_id")
        if payload.get("writable_cube_ids") != [user_id]:
            raise ValueError("fake MemOS add requires writable_cube_ids=[user_id]")
        self.added_messages.extend(dict(message) for message in messages)


class _FakeLLM:
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self._calls = calls

    def __call__(
        self,
        *,
        model_name: str = "",
        base_url: str = "",
        api_key: str = "",
        default_temperature: float = 0.01,
        default_max_tokens: int = 4096,
        **_: object,
    ) -> "_FakeLLM":
        del base_url, api_key, default_temperature, default_max_tokens
        if model_name != MODEL:
            raise ValueError(f"LoCoMo fake LLM expected {MODEL}, got {model_name!r}")
        return self

    def chat(self, messages: list[Any], **options: object) -> str:
        serialized = [
            {
                "role": str(getattr(message, "role", "")),
                "content": str(getattr(message, "content", "")),
            }
            for message in messages
        ]
        self._calls.append({"messages": serialized, "options": dict(options)})
        if len(serialized) == 1:
            return "Hangzhou."
        if len(serialized) == 2:
            return json.dumps({"label": "CORRECT"})
        raise ValueError(f"unexpected fake LLM message count: {len(serialized)}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--server-root",
        type=Path,
        default=Path(os.getenv("LOCOMO_SERVER_ROOT", DEFAULT_SERVER_ROOT)),
    )
    parser.add_argument("--run-tag", default="offline-simulation")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    output = args.output_dir.expanduser().resolve()
    if output.exists():
        raise FileExistsError(f"simulation output already exists: {output}")
    output.mkdir(parents=True, mode=0o700)

    repo_root = Path(__file__).resolve().parents[2]
    wrapper_path = repo_root / "template/evaluation/scripts/memos_locomo_server.py"
    if not wrapper_path.is_file():
        raise FileNotFoundError(f"MemOS LoCoMo wrapper does not exist: {wrapper_path}")
    sys.path.insert(0, str(repo_root))
    from template.evaluation.scripts import memos_locomo_server
    from template.evaluation.sut.memos_api import MemOSAPI

    fake_memos = _FakeMemOSServer()
    fake_memos.start()
    llm_calls: list[dict[str, Any]] = []
    fake_llm = _FakeLLM(llm_calls)
    original_llm: object | None = None
    gateway_module: ModuleType | None = None
    bridge: Any | None = None
    try:
        values = memos_locomo_server.build_server_environment(
            {
                "OUTPUT_DIR": str(output),
                "RUN_TAG": args.run_tag,
                "SCOPE_TAG": args.run_tag,
                "MEMOS_URL": fake_memos.url,
                "MEMOS_TASK_VISIBILITY_TIMEOUT_SECONDS": "2",
                "CONV_IDS": "0",
                "MAX_SESSIONS": "1",
                "MAX_TURNS": "5",
                "MAX_QA": "1",
                "CUTOFFS": "10",
                "RECALL_TOP_K": "200",
                "CONCURRENCY": "1",
                "LOCOMO_SERVER_ROOT": str(args.server_root.expanduser().resolve()),
                "LOCOMO_LLM_MODEL": MODEL,
                "LOCOMO_EMBED_MODEL": EMBEDDING_MODEL,
                "MEMOS_LLM_MODEL": MEMOS_MODEL,
                "MEMOS_EMBED_MODEL": EMBEDDING_MODEL,
            }
        )
        previous = {name: os.environ.get(name) for name in values}
        os.environ.update(values)
        try:
            effective = memos_locomo_server.validate_effective_models(values)
            gateway_module = memos_locomo_server.load_server_module(values)
            base = gateway_module.base
            original_llm = base.OpenAILLM
            base.OpenAILLM = fake_llm
            bridge = memos_locomo_server.install_server_adapter(
                gateway_module,
                api=MemOSAPI(fake_memos.url),
                scope_tag=values["SCOPE_TAG"],
                task_visibility_timeout_seconds=2.0,
            )
            exit_code = int(base.main())
        finally:
            if gateway_module is not None and original_llm is not None:
                gateway_module.base.OpenAILLM = original_llm
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

        checks = _verify_run(
            output=output,
            server_root=args.server_root.expanduser().resolve(),
            exit_code=exit_code,
            fake_memos=fake_memos,
            llm_calls=llm_calls,
            effective=effective,
            run_tag=args.run_tag,
            bridge_snapshot=bridge.snapshot() if bridge is not None else {},
        )
        evidence = {
            "schema_version": 1,
            "status": "passed",
            "offline": True,
            "docker_started": False,
            "real_model_requests": 0,
            "run_tag": args.run_tag,
            "server_root": str(args.server_root.expanduser().resolve()),
            "llm_model": effective["llm_model"],
            "embedding_model": effective["embedding_model"],
            "checks": checks,
            "artifacts": sorted(path.name for path in output.iterdir()),
        }
        atomic_write = getattr(gateway_module, "atomic_write_json", None)
        evidence_path = output / "memos_simulation.json"
        if callable(atomic_write):
            atomic_write(evidence_path, evidence, mode=0o600)
        else:
            evidence_path.write_text(
                json.dumps(evidence, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            evidence_path.chmod(0o600)
        print(json.dumps(evidence, indent=2, ensure_ascii=False, sort_keys=True))
        return 0
    finally:
        fake_memos.close()


def _verify_run(
    *,
    output: Path,
    server_root: Path,
    exit_code: int,
    fake_memos: _FakeMemOSServer,
    llm_calls: list[dict[str, Any]],
    effective: Mapping[str, str],
    run_tag: str,
    bridge_snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    if exit_code != 0:
        raise RuntimeError(f"server LoCoMo main returned {exit_code}")
    if effective != {
        "llm_model": MODEL,
        "embedding_model": EMBEDDING_MODEL,
        "extract_thinking_enabled": False,
        "extract_reasoning_effort": None,
    }:
        raise RuntimeError(f"unexpected effective models: {dict(effective)}")
    if len(llm_calls) != 2:
        raise RuntimeError(f"expected Answer and Judge calls, got {len(llm_calls)}")

    answer = llm_calls[0]["messages"]
    judge = llm_calls[1]["messages"]
    expected_question = _expected_question(server_root)
    if len(answer) != 1 or answer[0]["role"] != "user":
        raise RuntimeError("server Answer prompt shape changed")
    if expected_question not in answer[0]["content"]:
        raise RuntimeError("server Answer prompt lost the dataset question")
    if "The user moved to Hangzhou." not in answer[0]["content"]:
        raise RuntimeError("server Answer prompt lost the retrieved memory")
    if "(2023-05-08) The user moved to Hangzhou." not in answer[0]["content"]:
        raise RuntimeError("server Answer prompt lost inspect-returned memory time")
    if len(judge) != 2 or judge[0]["role"] != "system":
        raise RuntimeError("server Judge prompt shape changed")
    if judge[0]["content"] != _server_judge_system_prompt(server_root):
        raise RuntimeError("server Judge system prompt changed")
    if "Hangzhou." not in judge[1]["content"]:
        raise RuntimeError("server Judge prompt lost the generated answer")

    if not fake_memos.added_messages:
        raise RuntimeError("fake MemOS received no add calls")
    if fake_memos.status_requests < 2:
        raise RuntimeError("scheduler status was not observed before and after wait")
    if fake_memos.wait_requests != 1:
        raise RuntimeError("scheduler wait barrier was not called exactly once")
    if len(fake_memos.search_requests) != 1:
        raise RuntimeError("expected exactly one MemOS search")
    if fake_memos.search_requests[0].get("top_k") != 200:
        raise RuntimeError("server RECALL_TOP_K did not reach MemOS search")
    if fake_memos.search_requests[0].get("rerank") is not False:
        raise RuntimeError("MemOS search was not explicitly configured with rerank=false")
    users = bridge_snapshot.get("users")
    if not isinstance(users, Mapping):
        raise RuntimeError("MemOS bridge snapshot has no users")
    user = users.get(f"locomo_exp_user_0_{run_tag}")
    if not isinstance(user, Mapping) or user.get("inspect_calls") != 1:
        raise RuntimeError("server baseline did not inspect the MemOS search result")

    result_rows = _read_json_lines(output / "test_result_v5.json")
    conversation = next(
        (row for row in result_rows if row.get("conversation_id") == 0),
        None,
    )
    if conversation is None:
        raise RuntimeError("server result file has no conversation 0 result")
    if conversation.get("n_qa") != 1:
        raise RuntimeError(f"unexpected QA count: {conversation.get('n_qa')}")
    if conversation.get("cutoff_results", {}).get("top_10", {}).get(
        "accuracy", {}
    ).get("overall") != 1.0:
        raise RuntimeError("server result did not preserve top_10 accuracy")
    if len(_read_json_lines(output / "test_response_v50.json")) != 1:
        raise RuntimeError("server response artifact did not contain one QA")
    if len(_read_json_lines(output / "test_recall_v50.jsonl")) != 1:
        raise RuntimeError("server recall artifact did not contain one QA")

    return {
        "add_calls": len(fake_memos.added_messages),
        "scheduler_wait_calls": fake_memos.wait_requests,
        "search_calls": len(fake_memos.search_requests),
        "inspect_calls": user["inspect_calls"],
        "memos_http_surface": "add/search plus default async scheduler status/wait",
        "answer_prompt": "server baseline prompts.py",
        "judge_prompt": "server baseline prompts.py",
        "result_file": "test_result_v5.json",
        "correct": True,
    }


def _server_judge_system_prompt(server_root: Path) -> str:
    script_dir = server_root / "locomo"
    if str(script_dir) not in sys.path:
        sys.path.insert(0, str(script_dir))
    import prompts

    return str(prompts.JUDGE_SYSTEM_PROMPT)


def _expected_question(server_root: Path) -> str:
    dataset = server_root / "locomo/locomo10.json"
    conversations = json.loads(dataset.read_text(encoding="utf-8"))
    question = conversations[0]["qa"][0]["question"]
    conversation = conversations[0].get("conversation", {})
    speaker_a = conversation.get("speaker_a", "")
    speaker_b = conversation.get("speaker_b", "")
    question = question.replace(speaker_a, "user").replace(speaker_b, "assistant")
    if not isinstance(question, str) or not question.strip():
        raise RuntimeError("server LoCoMo conversation 0 QA 0 has no question")
    return question


def _read_json_lines(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise RuntimeError(f"missing server artifact: {path}")
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if not isinstance(payload, dict):
            raise RuntimeError(f"non-object JSON row in {path}")
        rows.append(payload)
    return rows


if __name__ == "__main__":
    raise SystemExit(main())
